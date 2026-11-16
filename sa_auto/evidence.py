"""Evidence capture and validation for a finished run. Code computes every number; no session can write them.

Validation of a C-harness-style result (runs.jsonl + summary.json + harness log):
  * every expected artifact present (else MissingArtifacts: retried, bounded, then FAILED);
  * the INSTRUMENT check passed -- the run re-made our submission and reproduced its numbers (else InvalidEvidence: the
    setup was wrong, not the configs);
  * EVERY scored row's score recomputed through the loaded scorer from its own class counts, region false calls and the
    round's T; a mismatch is an integrity failure (InvalidEvidence) -- the row is not trusted;
  * the summary agrees with the rows (counts, best score);
  * costs include FAILED configs and their engine / wall time, not only scored rows.
The result is labelled with its mode: DISCOVERY (published truth guided it: never deployable evidence), CONFIRMATION,
or REPLAY (an archived run served again).
"""
import hashlib
import json
import math
from pathlib import Path

from . import scoring

REQUIRED = ('summary.json', 'runs.jsonl', 'harness.txt')
TOL = 1e-6


class MissingArtifacts(RuntimeError):
    def __init__(self, missing):
        super().__init__(f'missing artifacts: {missing}')
        self.missing = missing


class InvalidEvidence(RuntimeError):
    pass


def config_hash(params):
    return hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()[:16]


def profile_hash(row):
    """A call-set PROFILE identity (class counts + region false calls). Not a VCF hash: two different call sets can
    share it, so it is used only to detect repeats, never to claim identity of calls."""
    key = {'cc': row.get('cc'), 'rfs': (row.get('prof') or {}).get('region_fp_snp'),
           'rfi': (row.get('prof') or {}).get('region_fp_indel')}
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:16]


def validate_c_result(files, targets, scorer_path=None, mode='DISCOVERY', gate=None, objective=None):
    """files: {name: path}. targets: the T the run scored at. Returns the evidence dict or raises."""
    missing = [n for n in REQUIRED if n not in files or not Path(files[n]).exists()]
    if missing:
        raise MissingArtifacts(missing)
    shas = {n: scoring.sha256_file(files[n]) for n in REQUIRED}
    log = Path(files['harness.txt']).read_text(errors='replace')
    if 'INSTRUMENT OK' not in log:
        raise InvalidEvidence('the INSTRUMENT check did not pass: the run did not reproduce our submission '
                              '(setup wrong, not the configs)')
    summary = json.loads(Path(files['summary.json']).read_text())
    rows, bad = [], []
    for i, ln in enumerate(open(files['runs.jsonl'])):
        if not ln.strip():
            continue
        try:
            rows.append(json.loads(ln))
        except json.JSONDecodeError:
            bad.append(i)
    if bad:
        raise InvalidEvidence(f'{len(bad)} unreadable row(s) in runs.jsonl (first at line {bad[0] + 1})')
    if not rows:
        raise InvalidEvidence('runs.jsonl is empty')
    ok = [r for r in rows if r.get('kind') == 'vcf' and r.get('score') is not None]
    failed = [r for r in rows if r not in ok]
    mismatches, gated, scorer_sha = [], 0, None
    for r in ok:
        rfp = float((r.get('prof') or {}).get('region_fp_snp', 0)) + float((r.get('prof') or {}).get('region_fp_indel', 0))
        comp = scoring.components(r['cc'], rfp, targets, gate=gate, path=scorer_path)
        scorer_sha = comp['scorer_sha256']
        if float(r['score']) == 0.0 and (comp['score'] or 0) > 0:
            gated += 1                                     # the plausibility gate zeroed it on the harness side
            continue
        if comp['score'] is None or not math.isclose(float(r['score']), comp['score'], abs_tol=TOL):
            mismatches.append((r.get('i'), r['score'], comp['score']))
    if mismatches:
        raise InvalidEvidence(f'{len(mismatches)} row score(s) do not match the loaded scorer at T={targets} '
                              f'(first: row {mismatches[0][0]} {mismatches[0][1]} vs {mismatches[0][2]})')
    runs = summary.get('runs') or {}
    if runs and int(runs.get('runs', len(rows))) != len(rows):
        raise InvalidEvidence(f'summary says {runs.get("runs")} runs, runs.jsonl has {len(rows)}')
    # 'best' is the best SEARCH row: our own submission, re-made as the instrument row (src 'ours'), is the baseline,
    # not a finding -- the harness's summary max_score excludes it the same way
    search = [r for r in ok if r.get('src') != 'ours']
    best = max(search, key=lambda r: r['score']) if search else None
    if best is not None and summary.get('max_score') is not None and \
            not math.isclose(float(summary['max_score']), float(best['score']), abs_tol=TOL):
        raise InvalidEvidence(f'summary max_score {summary["max_score"]} != best search row {best["score"]}')
    ours = next((r for r in ok if r.get('src') == 'ours'), None)

    def comp_of(r):
        rfp = float(r['prof'].get('region_fp_snp', 0)) + float(r['prof'].get('region_fp_indel', 0))
        return scoring.components(r['cc'], rfp, targets, gate=gate, path=scorer_path)
    out = {
        'mode': mode,
        'deployable': mode == 'CONFIRMATION',
        'label': {'DISCOVERY': 'oracle-assisted discovery (published truth guided the search): NOT deployable evidence',
                  'REPLAY': 'an archived run served again: its own identities, no new execution',
                  'CONFIRMATION': 'live-information-only decisions, assessed afterwards on published truth'}.get(mode, mode),
        'artifacts': shas, 'scorer_sha256': scorer_sha, 'targets': targets,
        'rows': len(rows), 'scored': len(ok), 'failed': len(failed), 'gated': gated,
        'failure_reasons': _top([str(r.get('reason') or r.get('kind')) for r in failed]),
        'costs': {'engine_s_scored': round(sum(float(r.get('engine_s') or 0) for r in ok), 1),
                  'engine_s_failed': round(sum(float(r.get('engine_s') or 0) for r in failed), 1),
                  'wall_s_all': round(sum(float(r.get('wall_s') or 0) for r in rows), 1),
                  'minutes': summary.get('minutes'), 'evaluations': len(rows)},
        'distinct_profiles': len({profile_hash(r) for r in ok}),
        'harness_eval_errors': sum(1 for ln in log.splitlines() if ln.startswith('eval error')),
        'baseline': None, 'best': None, 'best_minus_baseline': None, 'components_best_vs_baseline': None,
    }
    if ours is not None:
        out['baseline'] = {'score': ours['score'], 'config_hash': config_hash(ours['params'])}
    if best is not None:
        out['best'] = {'score': best['score'], 'config_hash': config_hash(best['params']), 'src': best.get('src'),
                       'params': best['params'], 'parent': best.get('parent'), 'profile_hash': profile_hash(best)}
    if ours is not None and best is not None:
        out['best_minus_baseline'] = best['score'] - ours['score']
        out['components_best_vs_baseline'] = scoring.delta(comp_of(ours), comp_of(best))
    if objective and objective.get('kind') == 'cap':
        rs, ri = float(objective['rs']), float(objective['ri'])

        def inside(r):
            p = r.get('prof') or {}
            return float(p.get('region_fp_snp', 1e18)) <= rs and float(p.get('region_fp_indel', 1e18)) <= ri
        cap_rows = [r for r in search if inside(r) and r.get('core') is not None]
        bc = max(cap_rows, key=lambda r: r['core']) if cap_rows else None
        out['cap'] = {'rs': rs, 'ri': ri, 'rows_inside': len(cap_rows),
                      'best_core_inside': bc['core'] if bc else None,
                      'best_inside': ({'score': bc['score'], 'core': bc['core'], 'params': bc['params'],
                                       'region_fp_snp': bc['prof'].get('region_fp_snp'),
                                       'region_fp_indel': bc['prof'].get('region_fp_indel'), 'cc': bc.get('cc')}
                                      if bc else None),
                      'ours_core': ours.get('core') if ours else None,
                      'ours_region_fp': ([ours['prof'].get('region_fp_snp'), ours['prof'].get('region_fp_indel')]
                                         if ours else None),
                      'target_core': objective.get('target_core')}
        out['best_core_within_caps'] = bc['core'] if bc else None
        if bc and objective.get('target_core') is not None:
            out['best_core_minus_target'] = bc['core'] - float(objective['target_core'])
    return out


def _top(xs, k=5):
    c = {}
    for x in xs:
        c[x] = c.get(x, 0) + 1
    return sorted(c.items(), key=lambda kv: -kv[1])[:k]
