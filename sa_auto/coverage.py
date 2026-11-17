"""COVERAGE TEST (Boris 2026-11-17: "I think the best config exists in our region, but we can't see it ... improve
coverage within promising [areas] through smac3 and polish" -> "yes" to testing it first).

The question, per revealed round: does any config INSIDE OUR OWN PROMISING AREAS beat the winner?
  1. The areas: from our live rows (scored on the key we had live), up to MAX_AREAS distinct areas among the top rows,
     each within AREA_SCORE_SPAN of the round's best; a new area must be "another area" from every one already taken
     by the miner's own test for restart seeds (4+ axes a tenth of their range apart, 3+ of them hard axes).
  2. Each area becomes a box: every numeric axis its centre +-BOX_SHARE of the axis's effective range (log range on a
     log axis); every categorical / boolean axis the values seen among the area's own top rows.
  3. On C, every area is searched side by side for the same hours, from the area's own top live configs plus uniform
     draws inside the box, scored on the PUBLISHED key (DISCOVERY: the published key guides the search; it answers
     "is it there", it is never a deployable result).
  4. The answer: the best published score found inside each area against the winner's and ours.
If yes on several rounds: the lever is coverage inside our areas (polish on the top areas, SMAC3's late lanes there).
If no: the winners sit in areas we never start in, and the lever is the starts (seeds, openings).
"""
import json
import math
from pathlib import Path

from . import config as C
from . import evidence as EV
from .replay import SMAC3, _done_rows, _ensure_prepped

MAX_AREAS = 5
TOP_ROWS = 40000             # deep enough to see the other areas (11-17: 3,000 rows all sat in the best config's area)
AREA_SCORE_SPAN = 1.0           # an area's centre is within this many points (live) of the round's best
BOX_SHARE = 0.125               # the box: centre +- this share of the axis's effective range
SEEDS_PER_AREA = 40
RANDOM_PER_AREA = 30
HOURS = 1.5
FAR, HARD = 4, 3                # "another area" (sa_propose.SEEDS_FAR / SEEDS_HARD)
SOFT_AXES = ('heterozygosity', 'indel_heterozygosity', 'contamination_fraction_to_filter', 'max_alternate_alleles',
             'max_num_haplotypes_in_population', 'min_dangling_branch_length',
             'standard_min_confidence_threshold_for_calling', 'phred_scaled_global_read_mismapping_rate')
#: the live miner's own caps that the round's stored bounds do not show (padding 0-40 in every producer since 10-25;
#: the base-quality axes' upper limit 40 from meta.json axis_upper)
EFFECTIVE = {'assembly_region_padding': (0, 40)}
#: the categorical axes the C harness searches (h/sa_search.py CATS); every other one is FIXED there
#: (dont_use_soft_clipped_bases False) and naming it in INV_CATS crashes the run at its start (11-17 04:02Z)
HARNESS_CATS = ('pcr_indel_model', 'recover_all_dangling_branches')


def axes_of(meta):
    """{axis: {'kind': 'num', 'lo', 'hi', 'log', 'int'} | {'kind': 'cat', 'values': [...]}} for the round."""
    out = {}
    logs = set(meta.get('log_axes') or ())
    upper = meta.get('axis_upper') or {}
    for a in meta['axes']:
        if a in (meta.get('axis_bounds') or {}):
            lo, hi = meta['axis_bounds'][a]
            lo, hi = EFFECTIVE.get(a, (lo, hi))
            if a in upper:
                hi = min(hi, upper[a])
            out[a] = {'kind': 'num', 'lo': float(lo), 'hi': float(hi), 'log': a in logs,
                      'int': isinstance(meta['axis_bounds'][a][0], int) and isinstance(meta['axis_bounds'][a][1], int)}
        else:
            out[a] = {'kind': 'cat'}
    return out


def _frac(ax, a, va, vb):
    d = ax[a]
    lo, hi = d['lo'], d['hi']
    if d['log'] and lo > 0 and va > 0 and vb > 0:
        return abs(math.log(va) - math.log(vb)) / max(1e-12, math.log(hi) - math.log(lo))
    return abs(va - vb) / max(1e-12, hi - lo)


def far(ax, a, b, hard_only=False):
    n = 0
    for x, d in ax.items():
        if hard_only and x in SOFT_AXES:
            continue
        va, vb = a.get(x), b.get(x)
        if va is None or vb is None:
            continue
        if d['kind'] == 'cat' or isinstance(va, (bool, str)) or isinstance(vb, (bool, str)):
            n += 1 if va != vb else 0
        else:
            n += 1 if _frac(ax, x, float(va), float(vb)) >= 0.10 - 1e-12 else 0
    return n


def another_area(ax, a, b):
    return far(ax, a, b) >= FAR and far(ax, a, b, hard_only=True) >= HARD


def find_areas(round_key, max_areas=MAX_AREAS):
    """-> (areas, info). Each area: {'centre': params, 'centre_score', 'members': [rows], 'box': {axis: [lo, hi]},
    'cats': {axis: [values]}, 'seeds': [{'params', 'src'}]}."""
    meta = json.loads((SMAC3 / round_key / 'meta.json').read_text())
    ax = axes_of(meta)
    rows, seen = [], set()
    for r in sorted((r for r in _done_rows(SMAC3 / round_key / 'trials.jsonl')
                     if r.get('score') is not None and not r.get('failed')), key=lambda r: -float(r['score'])):
        if r['config_id'] in seen:
            continue
        seen.add(r['config_id'])
        rows.append(r)
        if len(rows) >= TOP_ROWS:
            break
    if not rows:
        raise ValueError(f'{round_key}: no scored live rows')
    best = float(rows[0]['score'])
    centres = []
    for r in rows:
        if float(r['score']) < best - AREA_SCORE_SPAN:
            break
        if all(another_area(ax, r['params'], c['params']) for c in centres):
            centres.append(r)
            if len(centres) >= max_areas:
                break
    areas = [{'centre': c['params'], 'centre_score': float(c['score']), 'centre_id': c['config_id'], 'members': []}
             for c in centres]
    for r in rows:                                     # every top row joins the area of its nearest centre, if near
        d = [far(ax, r['params'], a['centre']) for a in areas]
        i = min(range(len(areas)), key=lambda j: d[j])
        if not another_area(ax, r['params'], areas[i]['centre']):
            areas[i]['members'].append(r)
    for a in areas:
        box, cats = {}, {}
        for x, d in ax.items():
            cv = a['centre'].get(x)
            if cv is None:
                continue
            if d['kind'] == 'cat' or isinstance(cv, (bool, str)):
                if x not in HARNESS_CATS:
                    continue
                vals = sorted({m['params'].get(x) for m in a['members'][:200] if m['params'].get(x) is not None} | {cv},
                              key=str)
                cats[x] = vals
                continue
            lo, hi, v = d['lo'], d['hi'], float(cv)
            if d['log'] and lo > 0 and v > 0:
                w = BOX_SHARE * (math.log(hi) - math.log(lo))
                blo, bhi = max(lo, math.exp(math.log(v) - w)), min(hi, math.exp(math.log(v) + w))
            else:
                w = BOX_SHARE * (hi - lo)
                blo, bhi = max(lo, v - w), min(hi, v + w)
            if d['int']:
                blo, bhi = int(math.floor(blo)), int(math.ceil(bhi))
            box[x] = [blo, bhi]
        a['box'], a['cats'] = box, cats
        a['seeds'] = [{'params': m['params'], 'src': 'area_live'} for m in a['members'][:SEEDS_PER_AREA]]
        a['n_members'] = len(a['members'])
        del a['members']
    info = {'live_best': best, 'top_rows': len(rows), 'areas': len(areas), 'axes': ax}
    return areas, info


def build_plan(round_key, exp_id, hours=HOURS, inflight=24):
    local = _ensure_prepped(round_key)
    rj = json.loads((local / 'round.json').read_text())
    if rj.get('winner') is None:
        raise ValueError(f'{round_key}: no winner score in round.json')
    areas, info = find_areas(round_key)
    if len(areas) < 2:
        raise ValueError(f'{round_key}: only {len(areas)} promising area(s) within {AREA_SCORE_SPAN} of the best')
    return {
        'kind': 'coverage', 'round_key': round_key, 'adapter': 'coverage_c', 'mode': 'DISCOVERY', 'role': 'diagnostic',
        'tag': local.name, 'chrom': rj['chrom'], 'published_T': float(rj['t_true']),
        'winner_score': float(rj['winner']), 'ours_published': float(rj['ours']) if rj.get('ours') is not None else None,
        'areas': [{k: a[k] for k in ('centre', 'centre_score', 'centre_id', 'box', 'cats', 'seeds', 'n_members')}
                  for a in areas],
        'area_info': {k: v for k, v in info.items() if k != 'axes'},
        'random_per_area': RANDOM_PER_AREA,
        # the reservation: the run's hours + a quarter hour for startup / fetch, never above the C harness ceiling of
        # 4 h (the governor allows 10% over a reservation before a stop, which covers a 4-h run's finish)
        'resources': {'hours': min(hours + 0.25, 4.0), 'inflight': inflight,
                      'evals': 60000 if hours > 2 else 20000, 'cpu_threads': 24, 'ram_gb': 48},
        'run_hours': hours,
        'criteria': {'metric': 'best_minus_winner', 'accept_at_least': 0.0, 'reject_below': 0.0, 'min_scored': 50},
        'reject_conditions': ['no config inside our own promising areas reaches the winner\'s published score',
                              'an area run fails its instrument check'],
        'expected': {'best_minus_winner': None,
                     'note': 'Boris 11-17: the best config exists inside our areas and we do not see it -> some area '
                             'reaches the winner when searched densely'},
        'author': 'coverage-test (code)', 'follow_ups_left': 0,
    }


def validate(files, plan, scorer_path=None):
    """files: {'a<i>/<name>': path}. Each area run validated at the published T; the best inside each area."""
    out_areas, scored, rows_n, failed_n, arts = [], 0, 0, 0, {}
    costs = {'engine_s_scored': 0.0, 'engine_s_failed': 0.0, 'wall_s_all': 0.0, 'evaluations': 0}
    win, ours = float(plan['winner_score']), plan.get('ours_published')
    for i, a in enumerate(plan['areas']):
        pre = f'a{i}/'
        f = {n[len(pre):]: q for n, q in files.items() if n.startswith(pre)}
        ev = EV.validate_c_result(f, plan['published_T'], scorer_path=scorer_path, mode='DISCOVERY')
        b = ev.get('best') or {}
        out_areas.append({'area': i, 'centre_live_score': a['centre_score'], 'n_members': a.get('n_members'),
                          'best_published': b.get('score'), 'best_params': b.get('params'),
                          'best_minus_winner': (b['score'] - win) if b.get('score') is not None else None,
                          'best_minus_ours': (b['score'] - ours) if (b.get('score') is not None and ours is not None)
                          else None, 'rows': ev['rows'], 'scored': ev['scored'], 'failed': ev['failed']})
        scored += ev['scored']
        rows_n += ev['rows']
        failed_n += ev['failed']
        for k in costs:
            costs[k] += (ev['costs'].get(k) or 0)
        arts.update({f'{pre}{k}': v for k, v in ev['artifacts'].items()})
    found = [x for x in out_areas if x['best_published'] is not None]
    top = max(found, key=lambda x: x['best_published']) if found else None
    return {'mode': 'DISCOVERY', 'deployable': False, 'kind': 'coverage',
            'label': 'coverage test: our own promising areas searched densely on the PUBLISHED key (oracle-assisted '
                     'discovery: it answers "is it there", it is never deployable)',
            'round_key': plan['round_key'], 'winner_score': win, 'ours_published': ours, 'areas': out_areas,
            'best_minus_winner': top['best_minus_winner'] if top else None,
            'best_minus_ours': top['best_minus_ours'] if top else None,
            'best_area': top['area'] if top else None,
            'areas_beating_winner': sum(1 for x in found if x['best_minus_winner'] >= 0),
            'baseline': {'ours_published': ours}, 'artifacts': arts, 'scored': scored, 'rows': rows_n,
            'failed': failed_n, 'costs': costs}
