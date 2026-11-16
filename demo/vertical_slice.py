"""THE VERTICAL SLICE, demonstrated on an ARCHIVED completed C experiment (no new GATK work):
durable record -> reservation -> C-style adapter (replay of search_agent/ctests/sa_hetcut_e7a9) -> completion
detection -> idempotent fetch + validation through the loaded scorer -> independent review handoff -> persisted
decision and next action -- with the controller KILLED at every transition point and restarted as a new instance, a
lost launch acknowledgement and a duplicate completion event.

usage: SA_AUTO_HOME=<empty dir> python demo/vertical_slice.py <archive dir> <scorer path> <out dir>
"""
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from sa_auto import config as C  # noqa: E402
from sa_auto.adapters.replay import ReplayAdapter  # noqa: E402
from sa_auto.controller import Controller, SimulatedCrash  # noqa: E402
from sa_auto.governor import Governor  # noqa: E402
from sa_auto.review import Sessions  # noqa: E402
from sa_auto.store import Store  # noqa: E402

POINTS = ('after_remote_id', 'after_launch', 'after_completion_event', 'after_fetch', 'after_evidence',
          'after_release', 'before_decision', 'after_decision')


def main(archive, scorer, out):
    C.SCORER_PATH = Path(scorer)
    C.ensure_dirs()
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    st = Store()
    gov = Governor(st)                                     # no budget profile: the C pool would be refused; replay runs
    rj = json.loads((Path(archive).parent / 'round_e7a9.json').read_text())
    ad = ReplayAdapter(archive, C.STATE / 'replay_remote', duration_s=0.0, faults={'lose_ack': 1})
    plan = {'round_key': rj['round_key'], 'adapter': 'replay', 'mode': 'REPLAY', 'role': 'refinement',
            'resources': {'hours': 1.5, 'inflight': 24, 'evals': 20000, 'cpu_threads': 24, 'ram_gb': 48},
            'criteria': {'metric': 'best_minus_baseline', 'accept_at_least': 0.02, 'reject_below': 0.0,
                         'min_scored': 100},
            'reject_conditions': ['best search config below our submission (best_minus_baseline < 0)',
                                  'INSTRUMENT check fails', 'any row score not reproduced by the loaded scorer'],
            'expected': {'best_minus_baseline': [-0.05, 0.10], 'note': "the agent's question: a hets-only SNP cut at "
                                                                      "the winner's false calls"},
            'targets': float(rj['t_true']), 'author': 'search-agent (archived plan, sa_hetcut_e7a9)',
            'rule_id': None, 'input_sha': None, 'follow_ups_left': 1,
            'archived_env': {'INV_OBJ': 'cap', 'INV_CAP_RS': '444.0', 'INV_CAP_RI': '505.0', 'seeds': 300, 'random': 100}}
    timeline = []
    c0 = Controller(st, gov, {'replay': ad}, sessions=Sessions('rules'), owner='controller-0')
    x = c0.submit("hets-only SNP cut at the winner's false calls? (the agent's archived C test, replayed)", plan,
                  mode='REPLAY', exp_id='X_demo_hetcut_e7a9')
    timeline.append(f'submitted {x} in PLANNED')
    # each controller instance carries EVERY remaining crash point: it dies at the first one its path reaches, and the
    # next instance takes over with the points after it. A point the path never reaches is reported as such.
    remaining = list(POINTS)
    hit = []
    for i in range(1, len(POINTS) + 2):
        if not remaining:
            break
        c = Controller(st, gov, {'replay': ad}, sessions=Sessions('rules'), owner=f'controller-{i}',
                       crash_points=tuple(remaining))
        before = st.get(x)['state']
        try:
            for _ in range(10):
                c.tick()
            timeline.append(f'controller-{i}: ran to {st.get(x)["state"]} without reaching {remaining} '
                            f'(not on this path)')
            remaining = []
        except SimulatedCrash as e:
            p = str(e)
            hit.append(p)
            timeline.append(f'controller-{i}: KILLED at {p} (state {before} -> {st.get(x)["state"]}); '
                            'a new instance takes over')
            remaining = remaining[remaining.index(p) + 1:]
            if p == 'after_completion_event':
                rid = st.get(x)['rec'].get('remote_id')
                dup = st.put_event('completed', x, {'remote_id': rid}, idem=f'{rid}:finished')
                timeline.append(f'  duplicate completion event injected: recorded again = {dup}')
    timeline.append(f'crash points reached and survived: {hit}; not on this path: '
                    f'{[p for p in POINTS if p not in hit]}')
    final = Controller(st, gov, {'replay': ad}, sessions=Sessions('rules'), owner='controller-final')
    for _ in range(10):
        final.tick()
    e = st.get(x)
    ledger = [dict(r) for r in st.db.execute('SELECT resource, amount, note FROM ledger WHERE exp_id=?', (x,))]
    record = {'experiment': e, 'history': st.history(x), 'artifacts': st.artifacts(x), 'ledger': ledger,
              'reservations': [dict(r) for r in st.db.execute('SELECT * FROM reservations WHERE exp_id=?', (x,))],
              'events': [dict(r) for r in st.db.execute('SELECT kind, idem, processed FROM events WHERE exp_id=?', (x,))],
              'follow_up': st.get(e['rec'].get('next_action', {}).get('child', '')) if
              (e['rec'].get('next_action') or {}).get('action') == 'spawn' else None,
              'replay_launch_records': sorted(p.name for p in (C.STATE / 'replay_remote').glob('*.json'))}
    (out / 'EXAMPLE_RECORD.json').write_text(json.dumps(record, indent=1, default=str, sort_keys=True))
    checks = {
        'final_state': e['state'],
        'one_launch': len(record['replay_launch_records']) == 1,
        'artifacts_recorded_once': len(record['artifacts']) == 3,
        'ledger_rows_unique': len({r['resource'] for r in ledger}) == len(ledger),
        'reservation_released': all(r['state'] == 'RELEASED' for r in record['reservations']),
        'rows_rescored_exactly_by_the_loaded_scorer': e['rec']['evidence']['scored'] - e['rec']['evidence']['gated'],
        'evidence_label': e['rec']['evidence']['label'],
        'decision': e['rec'].get('decision'), 'decision_reason': e['rec'].get('decision_reason'),
        'next_action': e['rec'].get('next_action'),
    }
    lines = timeline + ['', 'CHECKS:'] + [f'  {k}: {v}' for k, v in checks.items()]
    ev = e['rec']['evidence']
    lines += ['', 'EVIDENCE:', f'  rows {ev["rows"]} = scored {ev["scored"]} + failed {ev["failed"]}; gated {ev["gated"]}',
              f'  baseline (our submission re-made) {ev["baseline"]["score"]:.6f}; best search config '
              f'{ev["best"]["score"]:.6f}; best - baseline {ev["best_minus_baseline"]:+.6f}',
              f'  costs {ev["costs"]}', f'  scorer {ev["scorer_sha256"][:16]} at T {ev["targets"]}',
              f'  failure reasons {ev["failure_reasons"]}']
    (out / 'DEMO_TRANSCRIPT.txt').write_text('\n'.join(lines) + '\n')
    print('\n'.join(lines))
    return 0 if checks['one_launch'] and checks['artifacts_recorded_once'] and checks['ledger_rows_unique'] else 1


if __name__ == '__main__':
    sys.exit(main(*sys.argv[1:4]))
