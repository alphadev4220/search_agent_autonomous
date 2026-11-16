"""Configuration families: one hypothesis, its configs, its actual parents, its results, its budget and its next action.

A family owns: hypothesis and applicable context; generator version (content hash) and rule version; its configs with
their ACTUAL parents (parent_kind 'actual' = the config it was derived from; 'draw_champion' = the champion at draw time,
which is a start, not proven ancestry; 'none' = written whole); best results and per-class outcomes; call-set profile
hashes and failures; remaining budget and deadline; the next permitted action.

After each completed batch the policy chooses ONE explicit action:
    REFINE            continue refining around the family's best
    JOINT_COMPENSATE  the best gained in one class and lost in another: change the compensating axes together
    EXPAND_BOUNDARY   the best sits at the edge of what the family explored: widen that edge
    CONFIRM           an apparent improvement over the round's best: re-measure before believing it
    STOP              repeats, failures, exhausted hypothesis or budget, or no time left to finish a batch
A weak first batch does NOT end a family: it keeps at least `min_batches` proposal-feedback-follow-up cycles unless a
hard stop (failures, repeats, deadline, budget) fires.
"""
import time

ACTIONS = ('REFINE', 'JOINT_COMPENSATE', 'EXPAND_BOUNDARY', 'CONFIRM', 'STOP')
PARENT_KINDS = ('actual', 'draw_champion', 'none')


def open_family(store, fam_id, role, round_key, hypothesis, context, generator_hash, rule_id, rule_version,
                budget_configs, deadline_ts, min_batches=2, max_batches=6, bounds_explored=None):
    rec = {'hypothesis': hypothesis, 'context': context, 'generator_hash': generator_hash, 'rule_id': rule_id,
           'rule_version': rule_version, 'budget_configs': int(budget_configs), 'spent_configs': 0,
           'deadline_ts': float(deadline_ts), 'min_batches': int(min_batches), 'max_batches': int(max_batches),
           'batches': 0, 'best': None, 'history': [], 'bounds_explored': bounds_explored or {},
           'next_action': 'REFINE', 'exhausted': False}
    store.put_family(fam_id, role, round_key, rec, state='OPEN')
    return rec


def record_batch(store, fam_id, batch, rows):
    """rows: [{'config_hash', 'params', 'parent_hash', 'parent_kind', 'profile_hash', 'score', 'failed', 'cost_s',
    'classes': {cls: {'tp','fn','fp'}}}] -- failed configs included, with their cost."""
    fam = store.get_family(fam_id)
    rec = fam['rec']
    new = 0
    for r in rows:
        pk = r.get('parent_kind', 'none')
        if pk not in PARENT_KINDS:
            raise ValueError(f'parent_kind {pk}')
        if store.add_member(fam_id, r['config_hash'], batch, r.get('parent_hash'), pk, r.get('profile_hash'),
                            r.get('score'), r.get('failed', False), r.get('cost_s'),
                            {'params': r.get('params'), 'classes': r.get('classes')}):
            new += 1
    mem = store.members(fam_id, batch)
    ok = [m for m in mem if not m['failed'] and m['score'] is not None]
    best = max(ok, key=lambda m: m['score']) if ok else None
    prev_best = (rec.get('best') or {}).get('score')
    rec['batches'] = max(rec['batches'], batch)
    rec['spent_configs'] = len(store.members(fam_id))
    rec['history'].append({'batch': batch, 'n': len(mem), 'failed': sum(1 for m in mem if m['failed']),
                           'best': best['score'] if best else None,
                           'dup_profiles': len(ok) - len({m['callset_hash'] for m in ok}),
                           'cost_s': sum(float(m['cost_s'] or 0) for m in mem), 'ts': time.time()})
    if best and (prev_best is None or best['score'] > prev_best):
        rec['best'] = {'score': best['score'], 'config_hash': best['config_hash'], 'batch': batch,
                       'classes': best['rec'].get('classes'), 'params': best['rec'].get('params')}
    store.put_family(fam_id, fam['role'], fam['round_key'], rec, state=fam['state'])
    return new


def next_action(store, fam_id, now, batch_latency_s, round_best=None, fail_max=0.4, dup_max=0.5):
    """(action, why) after the latest batch, and persists it on the family."""
    fam = store.get_family(fam_id)
    rec = fam['rec']
    h = rec['history']
    last = h[-1] if h else None

    def done(a, why):
        rec['next_action'] = a
        rec['next_why'] = why
        store.put_family(fam_id, fam['role'], fam['round_key'], rec, state='CLOSED' if a == 'STOP' else 'OPEN')
        return a, why

    if last is None:
        return done('REFINE', 'no batch yet')
    # hard stops: these end a family whatever its batch count
    if now + batch_latency_s > rec['deadline_ts']:
        return done('STOP', f'a batch needs ~{batch_latency_s:.0f} s (measured end to end) and the deadline is nearer')
    if rec['spent_configs'] >= rec['budget_configs']:
        return done('STOP', f'budget spent: {rec["spent_configs"]} of {rec["budget_configs"]} configs')
    if rec.get('exhausted'):
        return done('STOP', 'the hypothesis is exhausted (stated by the reasoner, recorded)')
    if last['n'] >= 10 and last['failed'] / last['n'] >= fail_max:
        return done('STOP', f'{last["failed"]} of {last["n"]} configs failed (>= {fail_max:.0%})')
    if len(h) >= 2 and all((x['n'] - x['failed']) > 0 and x['dup_profiles'] / max(1, x['n'] - x['failed']) >= dup_max
                           for x in h[-2:]):
        return done('STOP', 'two batches in a row mostly repeated the same call-set profiles')
    if rec['batches'] >= rec['max_batches']:
        return done('STOP', f'{rec["batches"]} batches: the family\'s allowance')
    best = rec.get('best')
    if best and round_best is not None and best['score'] > round_best + 1e-9 and best['batch'] == last['batch']:
        return done('CONFIRM', f'its best {best["score"]:.4f} is above the round\'s best {round_best:.4f}: re-measure')
    improved = best is not None and best['batch'] == last['batch']
    if improved and best.get('classes') and rec.get('prev_classes'):
        up = [k for k, v in best['classes'].items() if v.get('tp', 0) > rec['prev_classes'].get(k, {}).get('tp', 0)]
        down = [k for k, v in best['classes'].items() if v.get('fp', 0) > rec['prev_classes'].get(k, {}).get('fp', 0)]
        if up and down:
            rec['prev_classes'] = best['classes']
            return done('JOINT_COMPENSATE', f'gained true calls in {up} but added false calls in {down}')
    if improved:
        rec['prev_classes'] = best.get('classes')
        edge = _at_edge(best.get('params') or {}, rec.get('bounds_explored') or {})
        if edge:
            return done('EXPAND_BOUNDARY', f'the best sits at the explored edge of {edge}')
        return done('REFINE', 'the latest batch improved the family best')
    if rec['batches'] < rec['min_batches']:
        return done('REFINE', f'batch {rec["batches"]} of at least {rec["min_batches"]}: a weak batch does not end a '
                              'family before its minimum opportunity')
    stale = len(h) >= 2 and all(x['best'] is None or (best and x['best'] < best['score']) for x in h[-2:])
    if stale:
        return done('STOP', 'two batches without improving the family best, after its minimum opportunity')
    return done('REFINE', 'no stop condition met')


def _at_edge(params, bounds, frac=0.05):
    edge = []
    for a, (lo, hi) in bounds.items():
        v = params.get(a)
        if isinstance(v, (int, float)) and hi > lo and (v - lo <= frac * (hi - lo) or hi - v <= frac * (hi - lo)):
            edge.append(a)
    return edge
