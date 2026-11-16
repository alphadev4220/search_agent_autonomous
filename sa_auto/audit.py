"""Evidence completeness audit of the RUNNING agent's records (read only): what its accounting misses, per round.

Findings (spec section 7), each with counts:
  entirely_failed_proposals   proposals with no scored config: absent from sa_study digests (built from scored rows)
  failed_time                 engine time of failed agent configs: not in the digests' lane_s (scored rows only)
  parent_is_draw_champion     agent rows' parent_hash is the champion at DRAW time (agent.py), also for whole configs
                              the agent wrote: a start, not ancestry -- beat_start is a comparison with it, not causation
  rows_without_rule_version   result rows carry agent_rule / agent_prop, no rule_version and no experiment id
  rows_without_search_epoch   result rows carry no search epoch: a proposal drawn into a LATER search is not visible
  seed_files_without_identity seeds entries logged without a content hash of the consumed seed file
  unversioned_behaviour_edits rule edits that changed behaviour (n) without a new version
This module resolves them in the ISOLATED system's own ingestion (ingest_round below records failed proposals, failed time,
parent kinds and versions); it changes nothing in the running agent.
"""
import collections
import hashlib
import json
from pathlib import Path


def _load_jsonl(path):
    out = []
    with open(path) as f:
        for ln in f:
            if ln.strip():
                try:
                    out.append(json.loads(ln))
                except json.JSONDecodeError:
                    pass
    return out


def round_audit(trials_path, proposals_path, round_key, digest_path=None, rules_path=None):
    rows = [r for r in _load_jsonl(trials_path) if r.get('event') == 'DONE' and r.get('generator') == 'agent']
    props = [p for p in _load_jsonl(proposals_path) if p.get('round_key') == round_key]
    by_prop = collections.defaultdict(list)
    for r in rows:
        by_prop[r.get('agent_prop')].append(r)
    scored = lambda r: not r.get('failed') and r.get('status') in ('SUCCESS', 'REUSE')  # noqa: E731
    logged_ids = [p.get('id') for p in props if p.get('id')]
    all_failed = [k for k, v in by_prop.items() if v and not any(scored(r) for r in v)]
    never_ran = [i for i in logged_ids if i not in by_prop]
    digest_props = set()
    if digest_path and Path(digest_path).exists():
        d = json.loads(Path(digest_path).read_text())
        digest_props = {g.get('prop') for g in d.get('agent') or []}
    failed_rows = [r for r in rows if not scored(r)]
    f = {
        'round_key': round_key, 'agent_rows': len(rows), 'proposals_logged': len(props),
        'entirely_failed_proposals': {'n': len(all_failed), 'ids': sorted(all_failed)[:20],
                                      'missing_from_digest': sorted(p for p in all_failed if p not in digest_props)[:20]},
        'proposals_with_no_rows': {'n': len(never_ran), 'ids': never_ran[:20]},
        'failed_time': {'failed_rows': len(failed_rows),
                        'engine_s': round(sum(float(r.get('runtime_s') or 0) for r in failed_rows), 1),
                        'scored_engine_s': round(sum(float(r.get('runtime_s') or 0) for r in rows if scored(r)), 1)},
        'parent_is_draw_champion': {'rows_with_parent_hash': sum(1 for r in rows if r.get('parent_hash')),
                                    'note': 'agent.py sets parent_hash = the champion at draw time (best.config_hash)'},
        'rows_without_rule_version': sum(1 for r in rows if 'rule_version' not in r),
        'rows_without_search_epoch': sum(1 for r in rows if r.get('search') is None),
        'seed_files_without_identity': sum(1 for p in props if p.get('kind') == 'seeds' and not p.get('file_sha256')),
    }
    if rules_path and Path(rules_path).exists():
        rules = json.loads(Path(rules_path).read_text()).get('rules', {})
        bad = []
        for rid, r in rules.items():
            for h in r.get('history') or []:
                w = str(h.get('what', ''))
                if w.startswith('edited') and ' n' in w.split(':')[0] and 'move' not in w.split(':')[0]:
                    bad.append(rid)
        f['unversioned_behaviour_edits'] = {'n': len(bad), 'rules': sorted(set(bad))[:20]}
    return f


def ingest_round(store, trials_path, proposals_path, round_key):
    """The isolated system's own complete ingestion of one round's agent results into role evidence: every proposal
    (entirely failed ones included), failed engine time, parent kind, rule version from the proposal log."""
    from . import roles
    rows = [r for r in _load_jsonl(trials_path) if r.get('event') == 'DONE']
    rows.sort(key=lambda r: r.get('ts') or 0)
    props = {p.get('id'): p for p in _load_jsonl(proposals_path) if p.get('round_key') == round_key and p.get('id')}
    best_before, best = [], float('-inf')
    for r in rows:
        best_before.append(best)
        if not r.get('failed') and isinstance(r.get('score'), (int, float)):
            best = max(best, r['score'])
    final_cfg = None
    if rows:
        ok = [r for r in rows if not r.get('failed') and isinstance(r.get('score'), (int, float))]
        final_cfg = max(ok, key=lambda r: r['score']).get('config_id') if ok else None
    groups = collections.defaultdict(lambda: {'n': 0, 'failed': 0, 'cost_s': 0.0, 'gain': 0.0, 'final': False})
    for r, bb in zip(rows, best_before):
        if r.get('generator') != 'agent':
            continue
        g = groups[(r.get('agent_rule'), r.get('agent_prop'))]
        g['n'] += 1
        g['cost_s'] += float(r.get('runtime_s') or 0)
        if r.get('failed') or not isinstance(r.get('score'), (int, float)):
            g['failed'] += 1
            continue
        if bb != float('-inf') and r['score'] > bb:
            g['gain'] += r['score'] - bb
        g['final'] = g['final'] or r.get('config_id') == final_cfg
    for pid, p in props.items():                          # proposals that never produced a row are kept too
        groups.setdefault((p.get('rule'), pid), {'n': 0, 'failed': 0, 'cost_s': 0.0, 'gain': 0.0, 'final': False})
    n = 0
    for (rule, pid), g in groups.items():
        ver = (props.get(pid) or {}).get('rule_version')
        n += roles.record_refinement(store, rule or '?', ver, round_key, parent_gain=None, round_best_gain=g['gain'],
                                     final_selection=g['final'], cost_s=g['cost_s'], failed=g['failed'],
                                     parent_kind='draw_champion', source=f'{pid}')
    return n


def file_identity(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()
