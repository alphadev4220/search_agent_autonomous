"""Scores and score components through the ACTUAL loaded scoring implementation (utils/scoring_v2.py), never a fixed
price per call. The scorer's identity is the sha256 of the file that was loaded; every number carries it.
"""
import hashlib
import importlib.util
import math

from . import config as C

CLASSES = ('snp_hom', 'snp_het', 'indel_1bp', 'indel_2_3bp', 'indel_4_7bp', 'indel_8bp')
_MOD = {}


def sha256_file(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(chunk), b''):
            h.update(b)
    return h.hexdigest()


def scorer(path=None):
    """(module, identity sha256) of the scoring implementation at path (default: the miner's utils/scoring_v2.py)."""
    path = str(path or C.SCORER_PATH)
    if path not in _MOD:
        sha = sha256_file(path)
        spec = importlib.util.spec_from_file_location(f'_sa_auto_scoring_{sha[:12]}', path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for need in ('compute_score_v2', 'difficulty_weighted_f1', 'DIFFICULTY_WEIGHTS', 'GERMLINE_FP_SCALE',
                     'V2_CORE_WEIGHT', 'V2_GERMLINE_WEIGHT'):
            if not hasattr(mod, need):
                raise RuntimeError(f'{path} has no {need}: not the scorer this code was written against')
        _MOD[path] = (mod, sha)
    return _MOD[path]


def class_counts(cc):
    """{'snp_hom': [tp, fn, fp], ...} or {'snp_hom': {'tp':..}} -> the scorer's {'cls': {'tp','fn','fp'}}."""
    out = {}
    for k in CLASSES:
        v = (cc or {}).get(k)
        if v is None:
            continue
        if isinstance(v, dict):
            out[k] = {'tp': int(v.get('tp', 0)), 'fn': int(v.get('fn', 0)), 'fp': int(v.get('fp', 0))}
        else:
            out[k] = {'tp': int(v[0]), 'fn': int(v[1]), 'fp': int(v[2])}
    return out


def components(cc, region_fp, targets, gate=None, path=None):
    """Every component of one call set's score, from the loaded scorer.

    cc: per-class counts; region_fp: region false calls (SNP + indel); targets: the target count T the scorer
    divides by; gate: optional dict of the plausibility-gate metrics (titv/hethom truth and query).
    Returns score (the scorer's own compute_score_v2), core, germline, fp_per_target, per-class F1 and the points each
    class holds and loses, the gate outcome, and the scorer identity."""
    mod, sha = scorer(path)
    counts = class_counts(cc)
    if not targets or targets <= 0:
        raise ValueError('targets (T) must be positive')
    fpt = float(region_fp) / float(targets)
    metrics = dict(gate or {})
    metrics['fp_per_target'] = fpt
    score = mod.compute_score_v2(metrics, counts)
    core = mod.difficulty_weighted_f1(counts)
    germ = math.exp(-fpt / float(mod.GERMLINE_FP_SCALE))
    gate_pass = mod.plausibility_gate(metrics) if hasattr(mod, 'plausibility_gate') else None
    w = dict(mod.DIFFICULTY_WEIGHTS)
    present = {k: c for k, c in counts.items() if (c['tp'] + c['fn']) > 0 or c['fp'] > 0}
    wsum = sum(w[k] for k in present) or 1.0
    per = {}
    for k, c in counts.items():
        tp, fn, fp = c['tp'], c['fn'], c['fp']
        p = tp / (tp + fp) if tp + fp else 0.0
        r = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * p * r / (p + r) if p + r else 0.0
        share = (w[k] / wsum) if k in present else 0.0
        per[k] = {'tp': tp, 'fn': fn, 'fp': fp, 'f1': f1,
                  'points': 100.0 * mod.V2_CORE_WEIGHT * share * f1,
                  'points_lost': 100.0 * mod.V2_CORE_WEIGHT * share * (1.0 - f1)}
    return {'score': score, 'core': core, 'germline': germ, 'fp_per_target': fpt, 'region_fp': float(region_fp),
            'targets': float(targets), 'gate_pass': gate_pass, 'classes': per,
            'germline_points_lost': 100.0 * mod.V2_GERMLINE_WEIGHT * (1.0 - germ), 'scorer_sha256': sha}


def delta(a, b):
    """b minus a for every component (both from components()); the per-class deltas in counts and points."""
    out = {k: (b[k] - a[k]) if isinstance(a.get(k), (int, float)) and isinstance(b.get(k), (int, float)) else None
           for k in ('score', 'core', 'germline', 'fp_per_target', 'region_fp')}
    out['classes'] = {}
    for k in CLASSES:
        ca, cb = a['classes'].get(k), b['classes'].get(k)
        if ca and cb:
            out['classes'][k] = {x: cb[x] - ca[x] for x in ('tp', 'fn', 'fp', 'f1', 'points')}
    if a.get('scorer_sha256') != b.get('scorer_sha256'):
        out['warning'] = 'components from DIFFERENT scorer identities'
    return out
