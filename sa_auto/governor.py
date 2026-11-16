"""The resource governor: every execution runs under a reservation taken atomically against aggregate limits.

* Per-job ceilings (the existing harness limits: sa_ctest.py MAX_HOURS 4, MAX_INFLIGHT 32, ...) are CEILINGS, not defaults:
  a plan asks for what it needs and is refused above the ceiling.
* Aggregate limits come from the approved budget profile (config/budget_profile.json). Without a valid profile the
  governor refuses every EXPENSIVE pool (C, live) and says why; simulated pools (replay, fake) need no profile.
* One agent experiment on C at a time (profile c_max_concurrent_experiments, 1 at first), enforced inside one
  BEGIN IMMEDIATE transaction so two controllers cannot both launch. The running agent's own C tests count as
  occupancy (adapter.external_busy()).
* Monitoring during execution: observe() compares the live use with the reservation and returns a stop reason.
* Yield: a YIELD flag file or adapter.priority_busy() (higher-priority work on the box) stops NEW dispatch; owned
  running work is drained or checkpointed by the controller through the adapter -- never another process.
* Extensions need remaining budget, a recorded reason and an authorization by someone other than the requester.
"""
import json
import time

from . import config as C
from .store import new_id

EXPENSIVE_POOLS = ('C', 'live')
#: the harness's own per-job ceilings (sa_ctest.py), mirrored here as ceilings only
CEILINGS = {'C': {'hours': 4.0, 'inflight': 32, 'evals': 200000, 'cpu_threads': 32, 'ram_gb': 64.0, 'disk_gb': 20.0,
                  'transfer_gb': 5.0},
            'live': {'configs': 2000},
            'replay': {'hours': 24.0, 'inflight': 64, 'evals': 10 ** 7, 'cpu_threads': 64, 'ram_gb': 256.0,
                       'disk_gb': 100.0, 'transfer_gb': 100.0},
            'fake': {'hours': 24.0, 'inflight': 64, 'evals': 10 ** 7, 'cpu_threads': 64, 'ram_gb': 256.0,
                     'disk_gb': 100.0, 'transfer_gb': 100.0}}
SIM_LIMITS = {'c_max_concurrent_experiments': 1, 'c_max_hours_per_day': 1000.0}


class Governor:
    def __init__(self, store, profile=None, problems=None, sim_limits=None):
        self.store = store
        if profile is None and problems is None:
            profile, problems = C.load_budget_profile()
        self.profile = profile
        self.problems = list(problems or [])
        self.sim = dict(SIM_LIMITS, **(sim_limits or {}))

    # ---- may this pool run at all? --------------------------------------------------------------------------------
    def expensive_allowed(self, pool):
        if pool not in EXPENSIVE_POOLS:
            return True, 'simulated pool'
        if not C.is_active():
            return False, f'inactive: {C.ACTIVE_FLAG} does not exist (a human creates it)'
        if self.profile is None:
            return False, '; '.join(self.problems) or 'no valid budget profile'
        if not (self.profile.get('enabled_pools') or {}).get(pool):
            return False, f'pool {pool} is not enabled in the budget profile'
        return True, 'active, profile valid, pool enabled'

    def limits(self, pool):
        if pool in EXPENSIVE_POOLS and self.profile:
            return dict(self.profile['limits'])
        return dict(self.sim)

    def yield_requested(self, adapter, own=None):
        """own: the remote name of OUR run on the resource, when one is running -- the adapter then discounts its load."""
        if (C.ROOT / 'YIELD').exists():
            return True, f'{C.ROOT / "YIELD"} exists'
        try:
            busy, why = adapter.priority_busy(own=own) if own else adapter.priority_busy()
        except Exception as e:                                          # noqa: BLE001
            return True, f'priority check failed ({type(e).__name__}): yielding to be safe'
        return bool(busy), why

    # ---- reservations ---------------------------------------------------------------------------------------------
    def try_reserve(self, exp, adapter):
        """(reservation id, why) or (None, why). Atomic: the concurrency check and the insert share one transaction."""
        pool = adapter.pool
        ok, why = self.expensive_allowed(pool)
        if not ok:
            return None, why
        plan = exp['rec'].get('plan') or {}
        want = dict(plan.get('resources') or {})
        ceil = CEILINGS.get(pool, {})
        over = {k: v for k, v in want.items() if k in ceil and float(v) > float(ceil[k])}
        if over:
            return None, f'over the per-job ceilings {ceil}: {over}'
        y, ywhy = self.yield_requested(adapter)
        if y:
            return None, f'yielding: {ywhy}'
        try:
            ext, ewhy = adapter.external_busy()
        except Exception as e:                                          # noqa: BLE001
            return None, f'occupancy check failed ({type(e).__name__}: {e}): not launching'
        if ext:
            return None, f'occupied by other work: {ewhy}'
        lim = self.limits(pool)
        max_conc = int(lim.get('c_max_concurrent_experiments', 1))
        day_h = float(lim.get('c_max_hours_per_day', 0.0))
        since = time.time() - 86400.0
        rid = new_id('R')
        with self.store.tx() as db:
            held = db.execute("SELECT exp_id, amounts FROM reservations WHERE pool=? AND state='HELD'",
                              (pool,)).fetchall()
            mine = [h for h in held if h['exp_id'] == exp['id']]
            if mine:                                      # a re-run step after a crash: the reservation exists already
                r = db.execute("SELECT id FROM reservations WHERE pool=? AND state='HELD' AND exp_id=?",
                               (pool, exp['id'])).fetchone()
                return r['id'], 'already reserved'
            if len(held) >= max_conc:
                return None, f'{len(held)} experiment(s) already hold {pool} (limit {max_conc})'
            used = db.execute('SELECT COALESCE(SUM(amount),0) s FROM ledger WHERE pool=? AND resource=? AND ts>=?',
                              (pool, 'alloc_hours', since)).fetchone()['s']
            held_h = sum(float(json.loads(h['amounts']).get('hours', 0.0)) for h in held)
            if day_h and used + held_h + float(want.get('hours', 0.0)) > day_h:
                return None, (f'daily budget: {used:.2f} h used + {held_h:.2f} h held + {want.get("hours", 0)} h wanted '
                              f'> {day_h} h')
            db.execute("INSERT INTO reservations (id, exp_id, pool, amounts, state, created) VALUES (?,?,?,?, 'HELD',?)",
                       (rid, exp['id'], pool, json.dumps(want, sort_keys=True), time.time()))
        return rid, f'reserved {want} on {pool}'

    def release(self, exp_id, reason):
        """Release every reservation the experiment holds; charge the allocated hours actually used (idempotent)."""
        out = []
        with self.store.tx() as db:
            rows = db.execute("SELECT * FROM reservations WHERE exp_id=? AND state='HELD'", (exp_id,)).fetchall()
            for r in rows:
                held_h = (time.time() - r['created']) / 3600.0
                cap = float(json.loads(r['amounts']).get('hours', held_h))
                db.execute("UPDATE reservations SET state='RELEASED', released=?, reason=? WHERE id=?",
                           (time.time(), reason, r['id']))
                db.execute('INSERT OR IGNORE INTO ledger (exp_id, pool, resource, amount, ts, note, idem) '
                           'VALUES (?,?,?,?,?,?,?)', (exp_id, r['pool'], 'alloc_hours', min(held_h, cap), time.time(),
                                                      f'reservation {r["id"]} released: {reason}',
                                                      f'{r["id"]}:alloc_hours'))
                out.append(r['id'])
        return out

    def holding(self, pool=None):
        q, a = "SELECT * FROM reservations WHERE state='HELD'", []
        if pool:
            q += ' AND pool=?'
            a.append(pool)
        return [dict(r, amounts=json.loads(r['amounts'])) for r in self.store.db.execute(q, a).fetchall()]

    # ---- monitoring during execution ------------------------------------------------------------------------------
    def observe(self, exp, use):
        """use: what the adapter measured now (elapsed_h, evals, cpu_threads, ram_gb, disk_gb). (None | stop reason)."""
        want = (exp['rec'].get('plan') or {}).get('resources') or {}
        grace = 1.10                                       # 10% over a reservation before a stop
        for k, cap_key in (('elapsed_h', 'hours'), ('evals', 'evals'), ('cpu_threads', 'cpu_threads'),
                           ('ram_gb', 'ram_gb'), ('disk_gb', 'disk_gb')):
            if k in use and cap_key in want and float(use[k]) > float(want[cap_key]) * grace:
                return f'{k} {use[k]} over the reservation {cap_key} {want[cap_key]}'
        return None

    # ---- the model-usage budget ------------------------------------------------------------------------------------
    def model_allowed(self, kind):
        """(ok, why) for starting ONE model session of `kind`: the system ACTIVE, an approved profile, and the
        sessions (and, if the profile sets it, the cost) of the last 24 h under its limits. No fallback is offered."""
        if not C.is_active():
            return False, f'inactive: {C.ACTIVE_FLAG} does not exist'
        if self.profile is None:
            return False, 'no approved budget profile: model sessions are not authorized'
        lim = self.profile['limits']
        since = time.time() - 86400.0
        n = self.store.spent('model', 'sessions', since)
        if n + 1 > float(lim['model_sessions_per_day']):
            return False, f'model budget: {n:.0f} session(s) in 24 h, limit {lim["model_sessions_per_day"]}'
        cap = lim.get('model_cost_usd_per_day')
        if cap is not None:
            usd = self.store.spent('model', 'cost_usd', since)
            if usd >= float(cap):
                return False, f'model budget: ${usd:.2f} in 24 h, limit ${cap}'
        return True, f'{n:.0f} of {lim["model_sessions_per_day"]} sessions used in 24 h'

    def charge_model_start(self, exp_id, kind, session_id):
        return self.store.charge(exp_id, 'model', 'sessions', 1, note=f'{kind} session {session_id}',
                                 idem=f'model:{session_id}:start')

    def charge_model_usage(self, exp_id, kind, session_id, cost_usd, tokens):
        self.store.charge(exp_id, 'model', 'cost_usd', float(cost_usd or 0.0), note=f'{kind} session {session_id}',
                          idem=f'model:{session_id}:cost')
        self.store.charge(exp_id, 'model', 'tokens', float(tokens or 0), note=f'{kind} session {session_id}',
                          idem=f'model:{session_id}:tokens')

    # ---- extensions -----------------------------------------------------------------------------------------------
    def extend(self, exp_id, extra, reason, requested_by, authorized_by):
        """Grow a reservation. Never by the requester itself; needs a reason and remaining budget."""
        if not reason or not reason.strip():
            raise PermissionError('an extension needs a recorded reason')
        if not authorized_by or authorized_by == requested_by:
            raise PermissionError('an extension must be authorized by someone other than the requester')
        with self.store.tx() as db:
            r = db.execute("SELECT * FROM reservations WHERE exp_id=? AND state='HELD'", (exp_id,)).fetchone()
            if r is None:
                raise KeyError(f'{exp_id} holds no reservation')
            am = json.loads(r['amounts'])
            lim = self.limits(r['pool'])
            ceil = CEILINGS.get(r['pool'], {})
            new = {k: float(am.get(k, 0.0)) + float(v) for k, v in extra.items()}
            over = {k: v for k, v in new.items() if k in ceil and v > float(ceil[k])}
            if over:
                raise PermissionError(f'extension over the per-job ceilings: {over}')
            day_h = float(lim.get('c_max_hours_per_day', 0.0))
            used = db.execute('SELECT COALESCE(SUM(amount),0) s FROM ledger WHERE pool=? AND resource=? AND ts>=?',
                              (r['pool'], 'alloc_hours', time.time() - 86400.0)).fetchone()['s']
            if day_h and used + new.get('hours', 0.0) > day_h:
                raise PermissionError(f'no remaining daily budget for +{extra.get("hours")} h')
            am.update(new)
            db.execute('UPDATE reservations SET amounts=?, reason=? WHERE id=?',
                       (json.dumps(am, sort_keys=True), f'extended by {authorized_by}: {reason}', r['id']))
        return am
