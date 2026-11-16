"""CALIBRATION: before any confirmation result is trusted, the live-only setup must reproduce our own LIVE score.

For a revealed round: our submitted config is re-scored by the C harness on a LIVE VARIANT of the round's data directory
(confirm.build_live_variant: the recovered key A had in the round, the live T, our live row as the only field entry). The
harness's own INSTRUMENT check then compares our config's re-made call set with our LIVE trial row: the profile exactly
(class totals, region false calls, ratios) and the score within 1e-9. INSTRUMENT OK = the confirmation instrument is
calibrated for that round; FAIL = it is not, and no confirmation result on it may be read.

The published side needs no new run: the harness's normal instrument on the published data directory already reproduces
our published numbers (every sa_ctest run checks it). The calibration report places our live score next to our published
score for the same config (the live-to-published offset), measured, not assumed.
"""
import json
import re
from pathlib import Path

from . import confirm

PROF = ('tp_snp', 'fn_snp', 'fp_snp', 'tp_indel', 'fn_indel', 'fp_indel', 'region_fp_snp', 'region_fp_indel',
        'titv_query_snp', 'hethom_query_snp', 'hethom_query_indel')


def _same_params(row_params, cfg):
    return bool(row_params) and all(row_params.get(a) == v for a, v in cfg.items() if a in row_params)


def our_live_row(trials_path, ours_cfg):
    """Our submitted config's DONE row in the round's trial store (the live score A had), or None."""
    hit = None
    with open(trials_path) as f:
        for ln in f:
            if '"DONE"' not in ln:
                continue
            r = json.loads(ln)
            if r.get('event') != 'DONE' or r.get('score') is None or r.get('failed'):
                continue
            if _same_params(r.get('params') or {}, ours_cfg):
                if hit is not None and abs(float(hit['score']) - float(r['score'])) > 1e-9:
                    raise ValueError('two live rows of our config with different scores: ambiguous')
                hit = hit or r
    return hit


def build(round_key, ctests_data, truth_dir, trials_path, dest):
    """The live variant for one round, locally, plus what the calibration compares. Raises when an input is missing."""
    ctests_data, dest = Path(ctests_data), Path(dest)
    ours_cfg = json.loads((ctests_data / 'ours_cfg.json').read_text())
    rj = json.loads((ctests_data / 'round.json').read_text())
    row = our_live_row(trials_path, ours_cfg)
    if row is None:
        raise ValueError(f'{round_key}: our submitted config has no scored live row in {trials_path}')
    if not row.get('fp_per_target'):
        raise ValueError(f'{round_key}: our live row has no fp_per_target')
    live_T = float(row['region_fp_total']) / float(row['fp_per_target'])
    live_m = {k: row.get(k) for k in PROF}
    live_m.update(advanced_score=float(row['score']), fp_per_target=float(row['fp_per_target']),
                  region_fp_total=row.get('region_fp_total'))
    man = confirm.build_live_variant(ctests_data, truth_dir, live_T, rj['our_sub'], live_m, dest)
    confirm.check_no_leak(dest)
    return {'round_key': round_key, 'tag': ctests_data.name, 'chrom': rj['chrom'], 'live_T': live_T,
            'published_T': float(rj['t_true']), 'live_score': float(row['score']), 'live_config_id': row.get('config_id'),
            'published_score': float(rj['ours']) if isinstance(rj.get('ours'), (int, float)) else None,
            'live_profile': live_m, 'ours_cfg': ours_cfg, 'variant_manifest': man}


_INSTR = re.compile(r'INSTRUMENT (OK|FAIL): our config -> score (\S+) vs published (\S+); profile (\{.*\})')


def validate(files, plan):
    """The calibration's evidence from the harness log (and rows when present). Never raises for a FAIL: a FAIL is
    the measured outcome. Raises only when the log has no instrument line at all."""
    from .evidence import MissingArtifacts, InvalidEvidence
    from .scoring import sha256_file
    if 'harness.txt' not in files or not Path(files['harness.txt']).exists():
        raise MissingArtifacts(['harness.txt'])
    log = Path(files['harness.txt']).read_text(errors='replace')
    m = _INSTR.search(log)
    if not m:
        raise InvalidEvidence('the harness log has no INSTRUMENT line: the run did not reach the calibration point')
    ok = m.group(1) == 'OK'
    hs = float(m.group(2))
    ref = float(m.group(3))
    try:
        prof = json.loads(m.group(4).replace("'", '"').replace('None', 'null'))
    except json.JSONDecodeError:
        prof = None
    cal = plan.get('calibration') or {}
    live = cal.get('live_profile') or {}
    diffs = {k: (prof.get(k), live.get(k)) for k in PROF if prof and live.get(k) is not None and prof.get(k) != live.get(k)}
    pub = cal.get('published_score')
    eng_s = wall_s = None
    if 'runs.jsonl' in files and Path(files['runs.jsonl']).exists():
        rows = [json.loads(x) for x in open(files['runs.jsonl']) if x.strip()]
        eng_s = sum(float(r.get('engine_s') or 0) for r in rows)
        wall_s = sum(float(r.get('wall_s') or 0) for r in rows)
    return {
        'mode': 'CALIBRATION', 'deployable': False,
        'label': 'calibration of the live-only confirmation instrument (no gain is claimed)',
        'artifacts': {n: sha256_file(p) for n, p in files.items() if Path(p).exists()},
        'calibration_reproduced': 1.0 if ok else 0.0, 'instrument': m.group(1),
        'harness_score': hs, 'live_score': ref, 'abs_diff': abs(hs - ref), 'profile_differences': diffs,
        'live_T': cal.get('live_T'), 'published_T': cal.get('published_T'), 'published_score': pub,
        'live_minus_published': (ref - pub) if pub is not None else None,
        'scored': 1, 'rows': 1, 'failed': 0,
        'costs': {'evaluations': 1, 'engine_s_scored': eng_s, 'engine_s_failed': 0.0, 'wall_s_all': wall_s},
        'baseline': {'score': ref}, 'best': {'score': hs}, 'best_minus_baseline': hs - ref,
    }
