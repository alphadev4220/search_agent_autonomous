"""Evidence per ROLE, kept apart, and a validated_gain record kept apart from the agent's operational 'proven' status.

A  OPENING / RESTART families: where development from the family FINISHES under a fixed budget (the end of the search it
   seeded against the round's best before it). A low raw seed score is not a reason to reject it; a later climb is an
   ASSOCIATION, not proof the seed caused it, unless it came from a controlled comparison (same round, same budget,
   with and without the seed).
B  REFINEMENT families: actual-parent gain, direct round-best gain, whether a config became the final selection, and the
   total cost (failed configs included) -- separately.
C  PREDICTORS: calibration (band coverage), ranking quality (rank correlation of predicted vs actual), error (MAE).
   Accurate prediction is not demonstrated score improvement.
validated_gain: written ONLY from an ACCEPTed CONFIRMATION experiment; it names its context, evidence, uncertainty and
the versions it applies to. It never reads or writes the agent's rules.json, so the operational 'proven' policy is
untouched.
"""
import math
import statistics

ROLES = ('opening', 'restart', 'refinement', 'predictor')
CAUSAL = ('direct', 'association', 'controlled')


def record_opening(store, subject, version, round_key, budget, finish_minus_before, seed_best_minus_before,
                   controlled=False, role='opening', source=''):
    rec = {'round_key': round_key, 'budget': budget, 'finish_minus_before': finish_minus_before,
           'seed_best_minus_before': seed_best_minus_before,
           'causal': 'controlled' if controlled else 'association', 'source': source}
    return store.put_role_evidence(role, subject, version, 'finish', rec, idem=f'{role}:{subject}:{version}:{round_key}')


def record_refinement(store, subject, version, round_key, parent_gain, round_best_gain, final_selection, cost_s,
                      failed, parent_kind, source=''):
    rec = {'round_key': round_key, 'parent_gain': parent_gain, 'parent_kind': parent_kind,
           'round_best_gain': round_best_gain, 'final_selection': bool(final_selection), 'cost_s': cost_s,
           'failed': failed, 'causal': 'direct' if round_best_gain and round_best_gain > 0 else 'none', 'source': source}
    return store.put_role_evidence('refinement', subject, version, 'batch', rec,
                                   idem=f'refinement:{subject}:{version}:{round_key}:{source}')


def record_prediction(store, subject, version, round_key, prop_id, band, actual):
    rec = {'round_key': round_key, 'prop': prop_id, 'band': band, 'actual': actual,
           'inside': band[0] - 1e-9 <= actual <= band[1] + 1e-9, 'mid': (band[0] + band[1]) / 2.0}
    return store.put_role_evidence('predictor', subject, version, 'prediction', rec,
                                   idem=f'predictor:{subject}:{version}:{round_key}:{prop_id}')


def _spearman(xs, ys):
    if len(xs) < 3:
        return None
    rx = {v: i for i, v in enumerate(sorted(range(len(xs)), key=lambda i: xs[i]))}
    ry = {v: i for i, v in enumerate(sorted(range(len(ys)), key=lambda i: ys[i]))}
    a = [rx[i] for i in range(len(xs))]
    b = [ry[i] for i in range(len(ys))]
    ma, mb = statistics.mean(a), statistics.mean(b)
    num = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    den = math.sqrt(sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b))
    return num / den if den else None


def summary(store, role, subject=None, version=None):
    ev = [e for e in store.role_evidence(role=role, subject=subject)
          if version is None or e['subject_version'] == str(version)]
    recs = [e['rec'] for e in ev]
    if role in ('opening', 'restart'):
        f = [r['finish_minus_before'] for r in recs if r['finish_minus_before'] is not None]
        return {'role': role, 'n': len(f), 'mean_finish': statistics.mean(f) if f else None,
                'above': sum(1 for x in f if x > 1e-9), 'controlled_n': sum(1 for r in recs if r['causal'] == 'controlled'),
                'causal': 'controlled' if recs and all(r['causal'] == 'controlled' for r in recs) else 'association'}
    if role == 'refinement':
        return {'role': role, 'n': len(recs),
                'round_best_gain': sum(float(r['round_best_gain'] or 0) for r in recs),
                'parent_gain_mean': statistics.mean([r['parent_gain'] for r in recs if r['parent_gain'] is not None])
                if any(r['parent_gain'] is not None for r in recs) else None,
                'finals': sum(1 for r in recs if r['final_selection']),
                'cost_h': sum(float(r['cost_s'] or 0) for r in recs) / 3600.0,
                'failed': sum(int(r['failed'] or 0) for r in recs)}
    if role == 'predictor':
        inside = [r['inside'] for r in recs]
        mids, acts = [r['mid'] for r in recs], [r['actual'] for r in recs]
        return {'role': role, 'n': len(recs), 'coverage': (sum(inside) / len(inside)) if inside else None,
                'mae': statistics.mean([abs(m - a) for m, a in zip(mids, acts)]) if recs else None,
                'rank_corr': _spearman(mids, acts),
                'note': 'prediction quality; NOT score improvement'}
    raise ValueError(role)


def record_validated_gain(store, exp, versions, context, gain, uncertainty):
    """Only from an ACCEPTed CONFIRMATION experiment. Raises otherwise."""
    if exp['state'] != 'ACCEPT' or exp['rec'].get('evidence', {}).get('mode') != 'CONFIRMATION':
        raise PermissionError('validated_gain comes only from an ACCEPTed CONFIRMATION experiment')
    cond = exp['rec'].get('model_condition') or {}
    if (cond.get('review') or {}).get('fallback', True) and exp['rec'].get('sessions') is not None:
        raise PermissionError('validated_gain needs a review on the requested model (this one was a fallback or '
                              'unrecorded): a different condition')
    rec = {'experiment': exp['id'], 'context': context, 'gain': gain, 'uncertainty': uncertainty,
           'versions': versions, 'model_condition': cond, 'evidence_artifacts': exp['rec']['evidence'].get('artifacts'),
           'note': 'separate from the operational proven status; does not change rules.json'}
    subj = (exp['rec'].get('plan') or {}).get('rule_id') or (exp['rec'].get('plan') or {}).get('generator_hash') or exp['id']
    return store.put_role_evidence('validated_gain', subj, versions.get('rule_version') or versions.get('generator_hash'),
                                   'validated_gain', rec, idem=f'vg:{exp["id"]}')


def allocate(candidates, total, floor_share=0.10):
    """Split `total` configs over candidate families by the evidence OF THEIR ROLE, with an exploration floor.

    candidates: [{'id', 'role', 'evidence': summary(...)}]. Openings/restarts by mean finish (+ how often above),
    refinements by round-best gain per cost hour, predictors get nothing (they do not generate). No single status label
    decides; a family with no evidence gets the floor."""
    gen = [c for c in candidates if c['role'] != 'predictor']
    if not gen:
        return {}

    def merit(c):
        e = c.get('evidence') or {}
        if c['role'] in ('opening', 'restart'):
            m = e.get('mean_finish')
            return 0.0 if m is None else max(0.0, m) + 0.01 * e.get('above', 0)
        if c['role'] == 'refinement':
            h = e.get('cost_h') or 0.0
            return 0.0 if not h else max(0.0, e.get('round_best_gain', 0.0)) / h
        return 0.0
    floor = int(total * floor_share / len(gen))
    rest = total - floor * len(gen)
    ms = {c['id']: merit(c) for c in gen}
    s = sum(ms.values())
    out = {c['id']: floor + (int(rest * ms[c['id']] / s) if s > 0 else rest // len(gen)) for c in gen}
    left = total - sum(out.values())
    for cid in sorted(out, key=lambda i: -ms[i])[:max(0, left)]:
        out[cid] += 1
    return out
