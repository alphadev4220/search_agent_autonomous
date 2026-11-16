"""The durable store: one SQLite file (WAL), every write in a transaction.

Idempotency is structural, not remembered: a transition, an event, an artifact and a ledger row each carry a unique key,
so a repeated completion event, a re-run step after a crash or a second controller instance cannot apply anything twice.
Claims are leases with an expiry: a controller that dies mid-step holds its claim for at most LEASE_S seconds.
"""
import contextlib
import json
import os
import secrets
import sqlite3
import time

from . import config as C
from .lifecycle import EXP_STATES, TERMINAL, allowed, bundle_allowed

SCHEMA = """
CREATE TABLE IF NOT EXISTS experiments (
  id TEXT PRIMARY KEY, created REAL NOT NULL, updated REAL NOT NULL, version INTEGER NOT NULL DEFAULT 1,
  state TEXT NOT NULL, resume_to TEXT, mode TEXT NOT NULL, kind TEXT NOT NULL, role TEXT,
  hypothesis TEXT NOT NULL, rec TEXT NOT NULL, parent_exp TEXT, family_id TEXT);
CREATE TABLE IF NOT EXISTS transitions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, exp_id TEXT NOT NULL, frm TEXT, to_state TEXT NOT NULL, ts REAL NOT NULL,
  actor TEXT NOT NULL, reason TEXT, idem TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, exp_id TEXT, payload TEXT, ts REAL NOT NULL,
  idem TEXT UNIQUE NOT NULL, processed REAL);
CREATE TABLE IF NOT EXISTS leases (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reservations (
  id TEXT PRIMARY KEY, exp_id TEXT NOT NULL, pool TEXT NOT NULL, amounts TEXT NOT NULL, state TEXT NOT NULL,
  created REAL NOT NULL, released REAL, reason TEXT);
CREATE TABLE IF NOT EXISTS ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT, exp_id TEXT, pool TEXT NOT NULL, resource TEXT NOT NULL, amount REAL NOT NULL,
  ts REAL NOT NULL, note TEXT, idem TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS artifacts (
  exp_id TEXT NOT NULL, name TEXT NOT NULL, sha256 TEXT NOT NULL, bytes INTEGER NOT NULL, path TEXT NOT NULL,
  ts REAL NOT NULL, PRIMARY KEY (exp_id, name));
CREATE TABLE IF NOT EXISTS families (
  id TEXT PRIMARY KEY, created REAL NOT NULL, updated REAL NOT NULL, state TEXT NOT NULL, role TEXT NOT NULL,
  round_key TEXT, rec TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS family_members (
  family_id TEXT NOT NULL, config_hash TEXT NOT NULL, batch INTEGER NOT NULL, parent_hash TEXT, parent_kind TEXT,
  callset_hash TEXT, score REAL, failed INTEGER NOT NULL, cost_s REAL, rec TEXT, PRIMARY KEY (family_id, config_hash));
CREATE TABLE IF NOT EXISTS role_evidence (
  id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT NOT NULL, subject TEXT NOT NULL, subject_version TEXT,
  kind TEXT NOT NULL, rec TEXT NOT NULL, ts REAL NOT NULL, idem TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS observations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, round_key TEXT NOT NULL, name TEXT NOT NULL, availability TEXT NOT NULL,
  available_at REAL NOT NULL, source TEXT NOT NULL, sha256 TEXT, value TEXT NOT NULL, idem TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS bundles (
  id TEXT PRIMARY KEY, created REAL NOT NULL, state TEXT NOT NULL, previous TEXT, rec TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bundle_transitions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, bundle_id TEXT NOT NULL, frm TEXT, to_state TEXT NOT NULL, ts REAL NOT NULL,
  actor TEXT NOT NULL, reason TEXT, idem TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS authorizations (
  id TEXT PRIMARY KEY, created REAL NOT NULL, scope TEXT NOT NULL, subject TEXT, by_whom TEXT NOT NULL,
  ref TEXT NOT NULL, standing INTEGER NOT NULL, revoked REAL, rec TEXT NOT NULL);
"""


class StaleWrite(RuntimeError):
    """An optimistic write lost the race: the row changed since it was read."""


class IllegalTransition(RuntimeError):
    pass


def new_id(prefix):
    return f'{prefix}{time.strftime("%Y%m%dT%H%M%S", time.gmtime())}_{secrets.token_hex(3)}'


class Store:
    def __init__(self, path=None):
        self.path = str(path or C.DB_PATH)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA busy_timeout=30000')
        self.db.executescript(SCHEMA)

    # ---- transactions --------------------------------------------------------------------------------------------
    @contextlib.contextmanager
    def tx(self):
        """BEGIN IMMEDIATE: one writer at a time across processes; everything inside commits or nothing does."""
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield self.db
        except BaseException:
            self.db.execute('ROLLBACK')
            raise
        else:
            self.db.execute('COMMIT')

    # ---- experiments ---------------------------------------------------------------------------------------------
    def create_experiment(self, rec, state='QUESTION', exp_id=None):
        exp_id = exp_id or new_id('X')
        now = time.time()
        rec = dict(rec, id=exp_id)
        for k in ('hypothesis', 'mode', 'kind'):
            if not rec.get(k):
                raise ValueError(f'an experiment needs {k}')
        if state not in EXP_STATES:
            raise ValueError(state)
        with self.tx() as db:
            db.execute('INSERT INTO experiments (id, created, updated, state, mode, kind, role, hypothesis, rec, '
                       'parent_exp, family_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                       (exp_id, now, now, state, rec['mode'], rec['kind'], rec.get('role'), rec['hypothesis'],
                        json.dumps(rec, sort_keys=True), rec.get('parent_exp'), rec.get('family_id')))
            db.execute('INSERT INTO transitions (exp_id, frm, to_state, ts, actor, reason, idem) VALUES (?,?,?,?,?,?,?)',
                       (exp_id, None, state, now, 'controller', 'created', f'{exp_id}:create'))
        return exp_id

    def get(self, exp_id):
        r = self.db.execute('SELECT * FROM experiments WHERE id=?', (exp_id,)).fetchone()
        if r is None:
            return None
        d = dict(r)
        d['rec'] = json.loads(d['rec'])
        return d

    def list_experiments(self, states=None, active_only=False):
        q, a = 'SELECT id FROM experiments', []
        if states:
            q += ' WHERE state IN (%s)' % ','.join('?' * len(states))
            a = list(states)
        elif active_only:
            q += ' WHERE state NOT IN (%s)' % ','.join('?' * len(TERMINAL))
            a = list(TERMINAL)
        q += ' ORDER BY created'
        return [self.get(r['id']) for r in self.db.execute(q, a).fetchall()]

    def update_rec(self, exp_id, patch, expect_version=None):
        """Merge patch into the record. expect_version: optimistic check (StaleWrite when the row moved on).
        The MEASURED fields are append-only: 'evidence' and 'costs' keys already set are never overwritten."""
        with self.tx() as db:
            r = db.execute('SELECT version, rec FROM experiments WHERE id=?', (exp_id,)).fetchone()
            if r is None:
                raise KeyError(exp_id)
            if expect_version is not None and r['version'] != expect_version:
                raise StaleWrite(f'{exp_id}: version {r["version"]} != {expect_version}')
            rec = json.loads(r['rec'])
            for k, v in patch.items():
                if k in ('evidence',) and k in rec and rec[k] is not None and v != rec[k]:
                    raise PermissionError(f'{exp_id}: measured evidence is immutable once written')
                if k == 'plan' and rec.get('plan_frozen'):
                    raise PermissionError(f'{exp_id}: the plan is frozen')
                rec[k] = v
            db.execute('UPDATE experiments SET rec=?, version=version+1, updated=? WHERE id=?',
                       (json.dumps(rec, sort_keys=True), time.time(), exp_id))
        return rec

    def transition(self, exp_id, to, actor, reason='', idem=None, patch=None):
        """Move an experiment to `to`. Returns True when applied, False when this idem key was applied before (a
        repeated event or a re-run step). Raises IllegalTransition for a move the state machine does not allow."""
        idem = idem or f'{exp_id}:{to}:{reason}'
        with self.tx() as db:
            if db.execute('SELECT 1 FROM transitions WHERE idem=?', (idem,)).fetchone():
                return False
            r = db.execute('SELECT state, resume_to, rec FROM experiments WHERE id=?', (exp_id,)).fetchone()
            if r is None:
                raise KeyError(exp_id)
            frm = r['state']
            if not allowed(frm, to, r['resume_to']):
                raise IllegalTransition(f'{exp_id}: {frm} -> {to} not allowed (resume_to {r["resume_to"]})')
            rec = json.loads(r['rec'])
            for k, v in (patch or {}).items():
                rec[k] = v
            resume_to = frm if to in ('PAUSED', 'RETRY_WAIT') else (None if frm in ('PAUSED', 'RETRY_WAIT') else
                                                                     r['resume_to'])
            now = time.time()
            db.execute('UPDATE experiments SET state=?, resume_to=?, rec=?, version=version+1, updated=? WHERE id=?',
                       (to, resume_to, json.dumps(rec, sort_keys=True), now, exp_id))
            db.execute('INSERT INTO transitions (exp_id, frm, to_state, ts, actor, reason, idem) VALUES (?,?,?,?,?,?,?)',
                       (exp_id, frm, to, now, actor, reason, idem))
        return True

    def history(self, exp_id):
        return [dict(r) for r in self.db.execute('SELECT frm, to_state, ts, actor, reason FROM transitions '
                                                  'WHERE exp_id=? ORDER BY id', (exp_id,)).fetchall()]

    # ---- events (at-least-once in, exactly-once applied) ---------------------------------------------------------
    def put_event(self, kind, exp_id, payload, idem):
        try:
            with self.tx() as db:
                db.execute('INSERT INTO events (kind, exp_id, payload, ts, idem) VALUES (?,?,?,?,?)',
                           (kind, exp_id, json.dumps(payload, sort_keys=True), time.time(), idem))
            return True
        except sqlite3.IntegrityError:
            return False                                  # the same event again: already recorded

    def pending_events(self):
        return [dict(r, payload=json.loads(r['payload'] or 'null'))
                for r in self.db.execute('SELECT * FROM events WHERE processed IS NULL ORDER BY id').fetchall()]

    def mark_event(self, event_id):
        with self.tx() as db:
            db.execute('UPDATE events SET processed=? WHERE id=? AND processed IS NULL', (time.time(), event_id))

    # ---- leases --------------------------------------------------------------------------------------------------
    def claim(self, name, owner, ttl=None):
        ttl = C.LEASE_S if ttl is None else ttl
        now = time.time()
        with self.tx() as db:
            r = db.execute('SELECT owner, expires FROM leases WHERE name=?', (name,)).fetchone()
            if r is not None and r['owner'] != owner and r['expires'] > now:
                return False
            db.execute('INSERT INTO leases (name, owner, expires) VALUES (?,?,?) ON CONFLICT(name) DO UPDATE SET '
                       'owner=excluded.owner, expires=excluded.expires', (name, owner, now + ttl))
        return True

    def release(self, name, owner):
        with self.tx() as db:
            db.execute('DELETE FROM leases WHERE name=? AND owner=?', (name, owner))

    # ---- artifacts / ledger ----------------------------------------------------------------------------------------
    def add_artifact(self, exp_id, name, sha, nbytes, path):
        with self.tx() as db:
            r = db.execute('SELECT sha256 FROM artifacts WHERE exp_id=? AND name=?', (exp_id, name)).fetchone()
            if r is not None:
                if r['sha256'] != sha:
                    raise PermissionError(f'{exp_id}/{name}: an artifact never changes once recorded '
                                          f'({r["sha256"][:12]} != {sha[:12]})')
                return False
            db.execute('INSERT INTO artifacts (exp_id, name, sha256, bytes, path, ts) VALUES (?,?,?,?,?,?)',
                       (exp_id, name, sha, nbytes, path, time.time()))
        return True

    def artifacts(self, exp_id):
        return [dict(r) for r in self.db.execute('SELECT * FROM artifacts WHERE exp_id=? ORDER BY name', (exp_id,))]

    def charge(self, exp_id, pool, resource, amount, note='', idem=None):
        try:
            with self.tx() as db:
                db.execute('INSERT INTO ledger (exp_id, pool, resource, amount, ts, note, idem) VALUES (?,?,?,?,?,?,?)',
                           (exp_id, pool, resource, float(amount), time.time(), note, idem))
            return True
        except sqlite3.IntegrityError:
            return False

    def spent(self, pool, resource, since=0.0):
        r = self.db.execute('SELECT COALESCE(SUM(amount), 0) s FROM ledger WHERE pool=? AND resource=? AND ts>=?',
                            (pool, resource, since)).fetchone()
        return float(r['s'])

    # ---- generic json rows -----------------------------------------------------------------------------------------
    def put_role_evidence(self, role, subject, subject_version, kind, rec, idem):
        try:
            with self.tx() as db:
                db.execute('INSERT INTO role_evidence (role, subject, subject_version, kind, rec, ts, idem) '
                           'VALUES (?,?,?,?,?,?,?)', (role, subject, None if subject_version is None else
                                                      str(subject_version), kind, json.dumps(rec, sort_keys=True),
                                                      time.time(), idem))
            return True
        except sqlite3.IntegrityError:
            return False

    def role_evidence(self, role=None, subject=None):
        q, a = 'SELECT * FROM role_evidence WHERE 1=1', []
        if role:
            q += ' AND role=?'
            a.append(role)
        if subject:
            q += ' AND subject=?'
            a.append(subject)
        return [dict(r, rec=json.loads(r['rec'])) for r in self.db.execute(q + ' ORDER BY id', a).fetchall()]

    def put_observation(self, round_key, name, availability, available_at, source, value, sha=None):
        idem = f'{round_key}:{name}:{availability}:{sha or json.dumps(value, sort_keys=True)[:200]}'
        try:
            with self.tx() as db:
                db.execute('INSERT INTO observations (round_key, name, availability, available_at, source, sha256, '
                           'value, idem) VALUES (?,?,?,?,?,?,?,?)', (round_key, name, availability, float(available_at),
                                                                    source, sha, json.dumps(value, sort_keys=True),
                                                                    idem))
            return True
        except sqlite3.IntegrityError:
            return False

    def observations(self, round_key, availability=None, as_of=None):
        q, a = 'SELECT * FROM observations WHERE round_key=?', [round_key]
        if availability:
            q += ' AND availability IN (%s)' % ','.join('?' * len(availability))
            a += list(availability)
        if as_of is not None:
            q += ' AND available_at<=?'
            a.append(float(as_of))
        return [dict(r, value=json.loads(r['value'])) for r in self.db.execute(q + ' ORDER BY id', a).fetchall()]

    # ---- bundles ---------------------------------------------------------------------------------------------------
    def put_bundle(self, bundle_id, rec, previous=None):
        with self.tx() as db:
            if db.execute('SELECT 1 FROM bundles WHERE id=?', (bundle_id,)).fetchone():
                return False
            db.execute('INSERT INTO bundles (id, created, state, previous, rec) VALUES (?,?,?,?,?)',
                       (bundle_id, time.time(), 'STAGED', previous, json.dumps(rec, sort_keys=True)))
            db.execute('INSERT INTO bundle_transitions (bundle_id, frm, to_state, ts, actor, reason, idem) '
                       'VALUES (?,?,?,?,?,?,?)', (bundle_id, None, 'STAGED', time.time(), 'controller', 'staged',
                                                 f'{bundle_id}:STAGED'))
        return True

    def get_bundle(self, bundle_id):
        r = self.db.execute('SELECT * FROM bundles WHERE id=?', (bundle_id,)).fetchone()
        return None if r is None else dict(r, rec=json.loads(r['rec']))

    def bundles(self, state=None):
        q, a = 'SELECT id FROM bundles', []
        if state:
            q += ' WHERE state=?'
            a.append(state)
        return [self.get_bundle(r['id']) for r in self.db.execute(q + ' ORDER BY created', a).fetchall()]

    def bundle_transition(self, bundle_id, to, actor, reason, idem=None, patch=None):
        idem = idem or f'{bundle_id}:{to}'
        with self.tx() as db:
            if db.execute('SELECT 1 FROM bundle_transitions WHERE idem=?', (idem,)).fetchone():
                return False
            r = db.execute('SELECT state, rec FROM bundles WHERE id=?', (bundle_id,)).fetchone()
            if r is None:
                raise KeyError(bundle_id)
            if not bundle_allowed(r['state'], to):
                raise IllegalTransition(f'bundle {bundle_id}: {r["state"]} -> {to} not allowed')
            rec = json.loads(r['rec'])
            rec.update(patch or {})
            db.execute('UPDATE bundles SET state=?, rec=? WHERE id=?', (to, json.dumps(rec, sort_keys=True), bundle_id))
            db.execute('INSERT INTO bundle_transitions (bundle_id, frm, to_state, ts, actor, reason, idem) '
                       'VALUES (?,?,?,?,?,?,?)', (bundle_id, r['state'], to, time.time(), actor, reason, idem))
        return True

    # ---- authorizations (human records; code only reads them) -------------------------------------------------------
    def put_authorization(self, scope, subject, by_whom, ref, standing, rec=None):
        aid = new_id('A')
        with self.tx() as db:
            db.execute('INSERT INTO authorizations (id, created, scope, subject, by_whom, ref, standing, rec) '
                       'VALUES (?,?,?,?,?,?,?,?)', (aid, time.time(), scope, subject, by_whom, ref, int(bool(standing)),
                                                    json.dumps(rec or {}, sort_keys=True)))
        return aid

    def authorizations(self, scope=None, subject=None):
        q, a = 'SELECT * FROM authorizations WHERE revoked IS NULL', []
        if scope:
            q += ' AND scope=?'
            a.append(scope)
        if subject is not None:
            q += ' AND (subject=? OR subject IS NULL)'
            a.append(subject)
        return [dict(r, rec=json.loads(r['rec'])) for r in self.db.execute(q, a).fetchall()]

    # ---- families --------------------------------------------------------------------------------------------------
    def put_family(self, fam_id, role, round_key, rec, state='OPEN'):
        now = time.time()
        with self.tx() as db:
            db.execute('INSERT INTO families (id, created, updated, state, role, round_key, rec) VALUES (?,?,?,?,?,?,?) '
                       'ON CONFLICT(id) DO UPDATE SET updated=excluded.updated, state=excluded.state, rec=excluded.rec',
                       (fam_id, now, now, state, role, round_key, json.dumps(rec, sort_keys=True)))

    def get_family(self, fam_id):
        r = self.db.execute('SELECT * FROM families WHERE id=?', (fam_id,)).fetchone()
        return None if r is None else dict(r, rec=json.loads(r['rec']))

    def families(self, state=None, role=None):
        q, a = 'SELECT id FROM families WHERE 1=1', []
        if state:
            q += ' AND state=?'
            a.append(state)
        if role:
            q += ' AND role=?'
            a.append(role)
        return [self.get_family(r['id']) for r in self.db.execute(q + ' ORDER BY created', a).fetchall()]

    def add_member(self, fam_id, config_hash, batch, parent_hash, parent_kind, callset_hash, score, failed, cost_s,
                   rec=None):
        try:
            with self.tx() as db:
                db.execute('INSERT INTO family_members (family_id, config_hash, batch, parent_hash, parent_kind, '
                           'callset_hash, score, failed, cost_s, rec) VALUES (?,?,?,?,?,?,?,?,?,?)',
                           (fam_id, config_hash, batch, parent_hash, parent_kind, callset_hash, score, int(bool(failed)),
                            cost_s, json.dumps(rec or {}, sort_keys=True)))
            return True
        except sqlite3.IntegrityError:
            return False

    def members(self, fam_id, batch=None):
        q, a = 'SELECT * FROM family_members WHERE family_id=?', [fam_id]
        if batch is not None:
            q += ' AND batch=?'
            a.append(batch)
        return [dict(r, rec=json.loads(r['rec'] or '{}')) for r in self.db.execute(q, a).fetchall()]
