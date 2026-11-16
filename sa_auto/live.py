"""THE LIVE LOOP around the running agent -- INACTIVE. It builds everything a live round would need and submits nothing
unless the system is ACTIVE, the budget profile enables the 'live' pool, and a standing authorization covers it.

At round start: a versioned context snapshot (PRE_SEARCH facts only; missing ones listed), retrieval of relevant wins AND
losses, a small PORTFOLIO of families from role evidence (allocation by role, with an exploration floor), each family
with its mechanism, expected class changes and uncertainty. Submission goes through the existing interface
(search_agent/tools/sa_propose.py) with the configured allocation; every proposal carries the experiment / family id,
the rule version and the EXPECTED SEARCH EPOCH, and is rejected as stale when the miner's search moved on.
"""
import hashlib
import json
import shlex
import time
from pathlib import Path

from . import config as C
from . import roles
from .knowledge import retrieve


class StaleEpoch(RuntimeError):
    pass


def read_state(path=None, max_age_s=120):
    """The miner's live/round.json (read only), or None when stale / absent."""
    p = Path(path or (C.SA_HOME / 'live' / 'round.json'))
    if not p.exists():
        return None
    st = json.loads(p.read_text())
    if max_age_s is not None and time.time() - float(st.get('written') or 0) > max_age_s:
        return None
    return st


def context_snapshot(state, profile=None):
    """PRE_SEARCH context of the round, versioned by its content hash. Missing facts are explicit."""
    want = ('round_key', 'region', 'chrom', 'donor', 'axes')
    ctx = {k: state.get(k) for k in want}
    ctx['reads'] = profile or state.get('reads')
    ctx['missing'] = [k for k in want + ('reads',) if ctx.get(k) in (None, {}, [])]
    ctx['as_of'] = float(state.get('written') or time.time())
    ctx['snapshot_hash'] = hashlib.sha256(json.dumps(ctx, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return ctx


def portfolio(store, ctx, candidates, past, total_configs):
    """candidates: [{'id', 'role', 'rule_id', 'rule_version', 'mechanism', 'expected_classes', 'uncertainty'}].
    Evidence per role from the store; allocation by role (roles.allocate); retrieval hits attached as evidence, not
    as answers. Competing hypotheses stay in the portfolio when the evidence is weak."""
    for c in candidates:
        c['evidence'] = roles.summary(store, c['role'], subject=c.get('rule_id')) if c['role'] != 'predictor' else None
    alloc = roles.allocate(candidates, total_configs)
    hits = retrieve({'features': (ctx.get('reads') or {}), 'as_of': ctx.get('as_of')}, past)
    return [{'family': c['id'], 'role': c['role'], 'rule_id': c.get('rule_id'), 'rule_version': c.get('rule_version'),
             'mechanism': c.get('mechanism'), 'expected_classes': c.get('expected_classes'),
             'uncertainty': c.get('uncertainty', 'high'), 'configs': alloc.get(c['id'], 0),
             'retrieval': [{'round_key': h['round_key'], 'won': h['won'], 'distance': round(h['distance'], 3),
                            'features_used': h['features_used']} for h in hits[:4]]}
            for c in candidates if alloc.get(c['id'], 0) > 0]


def proposal_command(rule_id, configs_path, predict, note, exp_id, fam_id, rule_version, epoch, opening=False,
                     dry=True):
    """The exact sa_propose.py call for one family batch. The note carries the identities the miner's row does not."""
    tag = f'[sa_auto exp={exp_id} fam={fam_id} rule_v={rule_version} epoch={epoch}]'
    args = ['/mnt/work/venv/bin/python', str(C.SA_PROPOSE), '--rule', rule_id, '--configs', '@' + str(configs_path),
            '--predict', json.dumps(predict), '--note', f'{tag} {note}'[:300]]
    if opening:
        args.append('--opening')
    if dry:
        args.append('--dry')
    return args


def check_epoch(state, expected_epoch):
    cur = int(state.get('search') or 0)
    if cur != int(expected_epoch):
        raise StaleEpoch(f'the miner is in search #{cur}; the proposal was made for #{expected_epoch}')
    return True


def submit(gov, state, batch, live_adapter_allowed=None):
    """Submit one family batch, or return the dry-run command. Refuses a stale epoch either way."""
    check_epoch(state, batch['epoch'])
    cmd = proposal_command(batch['rule_id'], batch['configs_path'], batch['predict'], batch.get('note', ''),
                           batch['exp_id'], batch['family'], batch['rule_version'], batch['epoch'],
                           opening=batch.get('opening', False), dry=True)
    ok, why = gov.expensive_allowed('live') if live_adapter_allowed is None else (live_adapter_allowed, 'test')
    if not ok:
        return {'submitted': False, 'why': why, 'dry_run': ' '.join(shlex.quote(a) for a in cmd)}
    raise NotImplementedError('live submission is not enabled in this build: it needs the reviewed production bridge '
                              '(docs/INTEGRATION.md) and a standing authorization')


def ingest_result(row, expected):
    """A live result row is booked on its family only if it carries the expected identities and epoch."""
    if row.get('search') is not None and int(row['search']) != int(expected['epoch']):
        raise StaleEpoch(f'result from search #{row["search"]}, family expected #{expected["epoch"]}')
    if expected.get('rule_version') is not None and row.get('rule_version') not in (None, expected['rule_version']):
        raise StaleEpoch(f'result of rule version {row.get("rule_version")}, family pinned {expected["rule_version"]}')
    return True
