"""FIELD MATCH (Boris 2026-11-17 "let's start with option 1": learn the field's configs from the outside).

In 16 of 104 revealed rounds the winner's call set was first submitted by minute 8.7 -- effectively that miner's starting
config for the round type (the known top owner and 5DnfcLyN among them). Per chosen round, the C harness searches the
FULL space for a config whose call set equals the winner's published one (h/sa_search.py's default objective: the
distance L to the winner's call profile; an exact match is logged as FIELD MATCH). Starts: the harness's defaults (our
live + DB configs + 200 uniform random) plus RANDOM extra uniform draws, so it can leave our own style.
The answer per round: an exact match (its config = a start for rounds of this type), or the nearest call set and how far.
DISCOVERY on the published key: never deployable as it stands; a matched config goes to the agent as seed material.
"""
import json
import re
from pathlib import Path

from . import evidence as EV
from .replay import _ensure_prepped

RANDOM = 400
HOURS = 1.5
LIVE_SEEDS = 50
#: the harness's DEFAULT starts read data/<tag>/seeds_live.json + seeds_db.json, which `sa_ctest.py prep` does not write
#: (11:26Z XFM_d6dd0732 crashed on it): field-match plans skip them and bring their own -- the round's top live configs
#: plus uniform draws over the full space
_END = re.compile(r'END runs (\d+) minutes ([\d.]+) match (True|False) best L ([\d.eE+-]+)')


def build_plan(round_key, exp_id, hours=HOURS, inflight=24, random=RANDOM):
    local = _ensure_prepped(round_key)
    rj = json.loads((local / 'round.json').read_text())
    field = json.loads((local / 'field.json').read_text())
    win = max(field, key=lambda f: f['m']['advanced_score'])
    if win.get('sub') == rj.get('our_sub'):
        raise ValueError(f'{round_key}: we won this round')
    from .replay import SMAC3, _done_rows
    seen, seeds = set(), []
    for r in sorted((r for r in _done_rows(SMAC3 / round_key / 'trials.jsonl')
                     if r.get('score') is not None and not r.get('failed')), key=lambda r: -float(r['score'])):
        if r['config_id'] not in seen:
            seen.add(r['config_id'])
            seeds.append({'params': r['params'], 'src': 'live_top'})
            if len(seeds) >= LIVE_SEEDS:
                break
    return {
        'kind': 'field_match', 'round_key': round_key, 'adapter': 'discovery_c', 'mode': 'DISCOVERY',
        'role': 'diagnostic', 'objective_spec': {'kind': 'match'}, 'random': random, 'chrom': rj['chrom'],
        'skip_default_seeds': True, 'seeds': seeds,
        'published_T': float(rj['t_true']), 'winner_score': float(win['m']['advanced_score']),
        'winner_profile': {k: win['m'].get(k) for k in ('tp_snp', 'fn_snp', 'fp_snp', 'tp_indel', 'fn_indel', 'fp_indel',
                                                         'region_fp_snp', 'region_fp_indel', 'titv_query_snp',
                                                         'hethom_query_snp', 'hethom_query_indel')},
        'winner_submitted_at': win.get('submitted_at'), 'ours_published': rj.get('ours'),
        'resources': {'hours': min(hours + 0.25, 4.0), 'inflight': inflight, 'evals': 60000, 'cpu_threads': 24,
                      'ram_gb': 48},
        'criteria': {'metric': 'field_match_found', 'accept_at_least': 1.0, 'reject_below': 1.0, 'min_scored': 50},
        'reject_conditions': ['no config in the full space reproduces the winner\'s published call set at this density'],
        'expected': {'field_match_found': None, 'note': 'the winner\'s minute-8.7 call set is a reachable config'},
        'author': 'field-match (code)', 'follow_ups_left': 0,
    }


def validate(files, plan, scorer_path=None):
    ev = EV.validate_c_result(files, plan['published_T'], scorer_path=scorer_path, mode='DISCOVERY')
    log = Path(files['harness.txt']).read_text(errors='replace')
    m = _END.search(log)
    matched = ('FIELD MATCH' in log) or bool(m and m.group(3) == 'True')
    rows = [json.loads(x) for x in open(files['runs.jsonl']) if x.strip()]
    cand = [r for r in rows if r.get('L') is not None and r.get('src') != 'ours' and r.get('kind') == 'vcf']
    near = min(cand, key=lambda r: float(r['L'])) if cand else None
    wp = plan['winner_profile']
    diff = ({k: (float((near.get('prof') or {}).get(k, 0)) - float(wp[k] or 0)) for k in wp if wp.get(k) is not None}
            if near else None)
    ev.update(kind='field_match', field_match_found=1.0 if matched else 0.0,
              best_L=(float(near['L']) if near else None), nearest_score=(near.get('score') if near else None),
              nearest_minus_winner=((near['score'] - plan['winner_score']) if near and near.get('score') is not None
                                    else None),
              nearest_profile_minus_winner=diff, nearest_params=(near.get('params') if near else None),
              winner_score=plan['winner_score'], end_line=(m.group(0) if m else None),
              baseline={'ours_published': plan.get('ours_published')})
    return ev
