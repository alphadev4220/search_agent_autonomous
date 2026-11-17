"""INTAKE: the search agent's C experiment requests become DISCOVERY experiments -- under a STANDING authorization.

Boris 2026-11-17: "yes, from now on, search agent can test on C without my confirm." That is recorded as a standing
authorization (scope 'c_experiment', subject 'search-agent'); without one, a request waits in the inbox. Every request is
validated by code (fields, axes, the budget profile's per-experiment limits) and frozen into a plan; the agent writes
the question, the objective, the sub-space and its predeclared criteria, never the budget or the evidence. Results are
reviewed by an independent Opus session and, being DISCOVERY, can at most ask for a CONFIRMATION.

Request (JSON, inbox/<request_id>.json, written by `python -m sa_auto.cli request FILE`):
  {"request_id": "R179a7", "round_key": "round_<16 hex>", "question": "...",
   "objective": {"kind": "cap", "rs": 292, "ri": 423, "target_core": 0.89047} | {"kind": "score"},
   "bounds": {"assembly_region_padding": [13, 20], ...}, "cats": {"recover_all_dangling_branches": [false, true]},
   "random": 300, "seeds": [{"params": {...}, "src": "..."}], "hours": 1.5, "inflight": 24,
   "criteria": {"metric": "best_core_within_caps" | "best_minus_baseline", "accept_at_least": x, "reject_below": y},
   "prediction": {...}, "rule_id": "r123", "rule_version": 2}
"""
import json
import os
import re
import time
from pathlib import Path

from . import config as C

INBOX = 'inbox'
METRICS = ('best_core_within_caps', 'best_minus_baseline', 'best_core_minus_target')
CATS_OK = {'pcr_indel_model': ['NONE', 'HOSTILE', 'AGGRESSIVE', 'CONSERVATIVE'],
           'recover_all_dangling_branches': [False, True]}


def inbox_dir():
    d = C.ROOT / INBOX
    (d / 'done').mkdir(parents=True, exist_ok=True)
    return d


#: the agent's reachability tests at the winner's caps (Boris 2026-11-17 ~04:05Z: "such test isn't needed") -- off;
#: the machinery stays for its tests and for a later decision
CAP_TESTS_ALLOWED = False

def validate_request(req, profile):
    """(plan, None) or (None, why)."""
    lim = (profile or {}).get('limits') or {}
    rid = str(req.get('request_id') or '')
    if not re.fullmatch(r'[A-Za-z0-9_]{2,32}', rid):
        return None, 'request_id: 2-32 letters, digits or _'
    if not re.fullmatch(r'round_[0-9a-f]{16}', str(req.get('round_key') or '')):
        return None, 'round_key must be round_<16 hex>'
    if not str(req.get('question') or '').strip():
        return None, 'a question is required'
    ob = req.get('objective') or {}
    if ob.get('kind') in ('cap', 'score') and not CAP_TESTS_ALLOWED:
        # Boris 2026-11-17 ~04:05Z: "such test isn't needed" -- a reachability test at the winner's caps searches the
        # area our live search already covered (we submitted the best of everything evaluated); the coverage test
        # (sa_auto coverage.py: our own promising areas, densely, on the published key, 4 rounds) answers it
        # (11-17 08:48Z the agent filed the same question as a "score" objective, R ca3fon: both kinds are closed)
        return None, ('cap / score reachability tests are not run (Boris 2026-11-17: they repeat the area the live search '
                      'already covered; the coverage test answers "is it inside our areas"). File C requests only for '
                      'what neither the coverage test nor the replays answer.')
    if ob.get('kind') not in ('cap', 'score'):
        return None, 'objective.kind must be cap or score'
    if ob['kind'] == 'cap' and not all(isinstance(ob.get(k), (int, float)) for k in ('rs', 'ri')):
        return None, 'a cap objective needs numeric rs and ri'
    hours = float(req.get('hours', 1.5))
    hmax = float(lim.get('c_max_hours_per_experiment') or 1.5)
    if not 0 < hours <= hmax:
        return None, f'hours must be in (0, {hmax}] (the approved per-experiment limit)'
    inflight = int(req.get('inflight', 24))
    if not 1 <= inflight <= min(32, int(lim.get('c_max_cpu_threads') or 24)):
        return None, f'inflight must be 1..{min(32, int(lim.get("c_max_cpu_threads") or 24))}'
    for k, v in (req.get('bounds') or {}).items():
        if not (isinstance(v, list) and len(v) == 2 and v[0] <= v[1]):
            return None, f'bounds.{k} must be [lo, hi]'
    for k, v in (req.get('cats') or {}).items():
        if k not in CATS_OK or not v or any(x not in CATS_OK[k] for x in v):
            return None, f'cats.{k}: allowed {CATS_OK.get(k)}'
    seeds = req.get('seeds') or []
    if len(seeds) > 3000 or any(not isinstance(s, dict) or not isinstance(s.get('params'), dict) for s in seeds):
        return None, 'seeds: at most 3000 {"params": {...}}'
    if not 0 <= int(req.get('random', 0)) <= 2000:
        return None, 'random: 0..2000'
    cr = req.get('criteria') or {}
    if cr.get('metric') not in METRICS or not isinstance(cr.get('accept_at_least'), (int, float)) or \
            not isinstance(cr.get('reject_below'), (int, float)):
        return None, f'criteria: metric in {METRICS} with numeric accept_at_least and reject_below (predeclared)'
    if cr['metric'] in ('best_core_within_caps', 'best_core_minus_target') and ob['kind'] != 'cap':
        return None, f'{cr["metric"]} needs a cap objective'
    tag = 'sa_' + req['round_key'][6:14]
    rj_path = C.CTESTS / 'data' / tag / 'round.json'
    plan = {'kind': 'discovery', 'round_key': req['round_key'], 'adapter': 'discovery_c', 'mode': 'DISCOVERY',
            'role': req.get('role', 'refinement'), 'objective_spec': ob, 'objective': ob['kind'],
            'bounds': req.get('bounds'), 'cats': req.get('cats'), 'random': int(req.get('random', 0)), 'seeds': seeds,
            'resources': {'hours': hours, 'inflight': inflight, 'evals': int(lim.get('c_max_evals_per_experiment') or 20000),
                          'cpu_threads': inflight, 'ram_gb': float(lim.get('c_max_ram_gb') or 48)},
            'criteria': {'metric': cr['metric'], 'accept_at_least': float(cr['accept_at_least']),
                         'reject_below': float(cr['reject_below']), 'min_scored': int(cr.get('min_scored', 50))},
            'reject_conditions': req.get('reject_conditions') or [f'{cr["metric"]} < {cr["reject_below"]}',
                                                                   'the INSTRUMENT check fails'],
            'expected': req.get('prediction') or {}, 'author': 'search-agent', 'request_id': rid,
            'rule_id': req.get('rule_id'), 'rule_version': req.get('rule_version'), 'follow_ups_left': 0,
            'targets_from': str(rj_path)}
    return plan, None


def ingest(store, controller):
    """Turn every authorized, valid inbox request into a PLANNED discovery experiment. Returns [(request_id, outcome)]."""
    out = []
    d = inbox_dir()
    auth = [a for a in store.authorizations(scope='c_experiment', subject='search-agent') if a['standing']]
    for p in sorted(d.glob('*.json')):
        try:
            req = json.loads(p.read_text())
        except json.JSONDecodeError as e:
            out.append((p.name, f'unreadable: {e}'))
            continue
        exp_id = f'XREQ_{req.get("request_id")}'
        if store.get(exp_id):
            os.replace(p, d / 'done' / p.name)
            out.append((req.get('request_id'), 'already an experiment'))
            continue
        if not auth:
            out.append((req.get('request_id'), 'waiting: no standing authorization for the agent\'s C experiments'))
            continue
        plan, why = validate_request(req, controller.gov.profile)
        if plan is None:
            (d / 'done' / (p.stem + '.REFUSED.txt')).write_text(why + '\n')
            os.replace(p, d / 'done' / p.name)
            out.append((req.get('request_id'), f'refused: {why}'))
            continue
        plan['authorization'] = {'id': auth[0]['id'], 'by': auth[0]['by_whom'], 'ref': auth[0]['ref']}
        controller.submit(req['question'], plan, mode='DISCOVERY', exp_id=exp_id,
                          extra={'request': {k: v for k, v in req.items() if k != 'seeds'},
                                 'request_file_sha256': __import__('hashlib').sha256(p.read_bytes()).hexdigest()})
        os.replace(p, d / 'done' / p.name)
        out.append((req.get('request_id'), f'PLANNED {exp_id}'))
    return out


def targets_from_plan(exp):
    plan = exp['rec'].get('plan') or {}
    if plan.get('targets') is not None:
        return plan['targets']
    p = plan.get('targets_from')
    if p and Path(p).exists():
        return float(json.loads(Path(p).read_text())['t_true'])
    return None
