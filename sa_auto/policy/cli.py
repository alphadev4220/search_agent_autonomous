"""The policy loop's driver and operator verbs.

  python -m sa_auto.policy.cli tick [--since ISO] [--captures N]   capture new revealed rounds, advance every cycle,
                                                                    start the next one when none is before its approval
  python -m sa_auto.policy.cli status                               every cycle: where it stands, what it waits for
  python -m sa_auto.policy.cli show <cycle>                         one cycle's state (diagnosis, proposal, C plan, ...)
  python -m sa_auto.policy.cli approve <cycle> --by NAME --ref "their words"     answer a pending approval: yes
  python -m sa_auto.policy.cli reject  <cycle> --by NAME --ref "their words"     answer a pending approval: no
  python -m sa_auto.policy.cli autonomy on|off|status [--by NAME --ref "their words"]   the agent acts without an operator
  python -m sa_auto.policy.cli stop --why "..."  /  resume --by NAME --ref "..."   the kill switch (policy/STOP)

AUTONOMY (Boris 2026-12-03 "I want the langgraph agent do everything without me"; autonomy.py, build.py): when on,
every tick also approves an ADVANCE review (one live trial at a time), arms the bundle's loader for the round in
progress, arms its undo on a ROLLBACK or a tripwire, and builds a code proposal (a builder session in a scratch
worktree, the full suite on C). policy/STOP stops all of it, armed scripts included.

ONE CYCLE AT A TIME before its approval (diagnose, propose, run on C, review): the model sessions and the C comparisons
are the scarce resources (the governor's 30 sessions a day, one C experiment at a time). Every revealed round is still
captured (code, no model), and a new cycle reads the scored captures no earlier cycle used, the newest as its focus.
"""
import argparse
import json
import sys
import time

from .. import config as C
from . import capture as CP
from . import graph as G

#: the replay tree on C (trees/<commit>): the code both arms run; a candidate's settings must have consumers in it
REPLAY_TREE = '/mnt/work/minos_worktree/policy_replay/trees/f548de6'
#: the PEAK-PORTFOLIO tree on C (trees/<commit>, feat/peaks): C's peak mapping runs its solver in MAP mode
MAP_TREE = '/mnt/work/minos_worktree/policy_replay/trees/094e81a'
#: the loop's first round: rounds before it are never cycles of their own (they stay readable as captures)
DEFAULT_SINCE = '2026-12-02T00:00:00+00:00'
CYCLE_ROUNDS = 6


def registry_path():
    return G.policy_dir() / 'cycles.json'


def registry():
    try:
        return json.loads(registry_path().read_text())
    except (OSError, ValueError):
        return {}


def save_registry(reg):
    CP.write_json_atomic(registry_path(), reg)


def real_loop():
    from ..store import Store
    from ..governor import Governor
    from .sessions import PolicySessions
    st = Store()
    gov = Governor(st)
    lim = (gov.profile or {}).get('limits') or {}
    from .replay import PolicyReplay, LANES, WALL_MIN
    from . import promote as PR
    from pathlib import Path as _P
    from .cbudget import CBudget
    deps = G.Deps(PolicySessions(backend='claude', governor=gov),
                  run_c=PolicyReplay(REPLAY_TREE, lanes=LANES, wall_min=WALL_MIN, budget=CBudget(gov)),
                  promote=lambda s: PR.promote(s, _P(REPLAY_TREE).name), observe=PR.observe,
                  limits=dict({k: lim.get(k) for k in ('c_max_cpu_threads', 'c_max_hours_per_experiment',
                                                       'c_max_evals_per_experiment', 'c_max_hours_per_day')},
                              replay={'lanes': LANES, 'wall_min_per_arm': WALL_MIN, 'arms_per_round': 2,
                                      'tree': REPLAY_TREE, 'max_rounds': 3,
                                      'scaling': 'budget counts x lanes/480; mechanism counts and times kept',
                                      'budget': 'every C job holds a governor reservation within '
                                                'c_max_hours_per_experiment; a screen runs the rounds that fit'}))
    return G.Loop(deps)


def pre_approval(vals, ints):
    """A cycle still using the scarce resources: open, not waiting for an approval, not yet approved."""
    return not vals.get('closed') and not ints and not vals.get('approval')


def tick(loop, since=DEFAULT_SINCE, max_captures=4, log=print, autonomy=None):
    out = {'captured': [], 'advanced': {}, 'started': None}
    # 1. captures: the newest frozen rounds first, each until its published scores are in
    have = {}
    for p in CP.captures_dir().glob('round_*.json'):
        try:
            c = json.loads(p.read_text())
            pub = c.get('published') or {}
            have[c['round_id']] = 'scored' if CP.is_final(pub) else (pub.get('state') if pub.get('state') != 'scored'
                                                                      else 'scoring')
        except (OSError, ValueError, KeyError):
            continue
    todo = [r for r in reversed(CP.round_ids(since_ts=CP.t_of(since))) if have.get(r) != 'scored']
    for rid in todo[:max_captures]:
        try:
            cap, _p = CP.capture(rid, force=True)
            have[rid] = 'scored' if CP.is_final(cap.get('published')) else (cap.get('published') or {}).get('state')
            out['captured'].append((rid, have[rid]))
        except Exception as e:  # noqa: BLE001 -- one round's capture never stops the loop
            out['captured'].append((rid, f'error {type(e).__name__}: {e}'))
    # 2. every cycle one step further
    reg = registry()
    busy = False
    for cid in sorted(reg):
        try:
            vals, nxt, ints = loop.advance(cid)
        except Exception as e:  # noqa: BLE001 -- one cycle's error never stops the others
            out['advanced'][cid] = {'error': f'{type(e).__name__}: {e}'}
            busy = True
            continue
        out['advanced'][cid] = {'status': vals.get('status'), 'wait': vals.get('wait'), 'next': nxt,
                                'approval_pending': bool(ints), 'closed': bool(vals.get('closed'))}
        busy |= pre_approval(vals, ints)
    # 2b. THE AUTONOMY: the operator's acts (approve, arm, undo, build), each under its guards
    if autonomy is not None:
        try:
            out['autonomy'] = autonomy(loop, reg)
        except Exception as e:  # noqa: BLE001 -- never stops the loop's own steps
            out['autonomy'] = {'error': f'{type(e).__name__}: {e}'}
    # 3. the next cycle, when none is before its approval
    if not busy:
        used = {r for c in reg.values() if not c.get('defect') for r in c.get('rounds') or ()}
        scored = sorted(r for r, st in have.items() if st == 'scored' and CP.t_of(r) >= CP.t_of(since))
        fresh = [r for r in scored if r not in used]
        if fresh:
            rounds = fresh[-CYCLE_ROUNDS:]
            cap = json.loads((CP.captures_dir() / f'{_rk(rounds[-1])}.json').read_text())
            cid = base = 'PC_' + cap['round_key'][6:14]
            k = 2
            while cid in reg:                       # the same focus round again (after a defect): a new id
                cid, k = f'{base}_{k}', k + 1
            reg[cid] = {'rounds': rounds, 'created': time.time()}
            save_registry(reg)
            vals, nxt, ints = loop.start(cid, rounds)
            out['started'] = cid
            out['advanced'][cid] = {'status': vals.get('status'), 'wait': vals.get('wait'), 'next': nxt,
                                    'approval_pending': bool(ints), 'closed': bool(vals.get('closed'))}
    log(json.dumps(out, default=str, indent=1))
    return out


def _rk(round_id):
    for p in CP.captures_dir().glob('round_*.json'):
        try:
            c = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if c.get('round_id') == round_id:
            return c['round_key']
    raise KeyError(round_id)


def main(argv=None):
    ap = argparse.ArgumentParser(prog='sa_auto.policy.cli')
    sub = ap.add_subparsers(dest='cmd', required=True)
    t = sub.add_parser('tick')
    t.add_argument('--since', default=DEFAULT_SINCE)
    t.add_argument('--captures', type=int, default=4)
    sub.add_parser('status')
    s = sub.add_parser('show')
    s.add_argument('cycle')
    r = sub.add_parser('redo')
    r.add_argument('cycle')
    r.add_argument('--step', required=True, choices=('diagnose', 'propose', 'run_c', 'protocol', 'review'))
    r.add_argument('--why', required=True)
    b = sub.add_parser('built')
    b.add_argument('cycle')
    b.add_argument('--commit', required=True)
    b.add_argument('--tree', required=True, help='the replay tree on C, trees/<commit>')
    b.add_argument('--switch', action='append', required=True, help='K=V that switches the change on (repeatable)')
    o = sub.add_parser('reopen')
    o.add_argument('cycle')
    o.add_argument('--why', required=True)
    d = sub.add_parser('close')
    d.add_argument('cycle')
    d.add_argument('--defect', required=True, help='what was wrong with its evidence')
    for verb in ('approve', 'reject'):
        a = sub.add_parser(verb)
        a.add_argument('cycle')
        a.add_argument('--by', required=True)
        a.add_argument('--ref', required=True)
    au = sub.add_parser('autonomy')
    au.add_argument('mode', choices=('on', 'off', 'status'))
    au.add_argument('--by')
    au.add_argument('--ref')
    au.add_argument('--acts', help='comma list of approve,arm,undo,build (default: all)')
    ln = sub.add_parser('load-now')
    ln.add_argument('cycle')
    ln.add_argument('--by', required=True)
    ln.add_argument('--ref', required=True)
    ln.add_argument('--force', action='store_true', help='load even though the round in progress has a submission '
                                                          '(a restart then forfeits the rest of that round)')
    et = sub.add_parser('end-trial')
    et.add_argument('cycle')
    et.add_argument('--by', required=True)
    et.add_argument('--ref', required=True)
    rv = sub.add_parser('revise-build')
    rv.add_argument('cycle')
    rv.add_argument('--why', required=True, help='the requirement the builder adds to its build')
    sp = sub.add_parser('stop')
    sp.add_argument('--why', required=True)
    rs = sub.add_parser('resume')
    rs.add_argument('--by', required=True)
    rs.add_argument('--ref', required=True)
    args = ap.parse_args(argv)
    from . import autonomy as AU
    if args.cmd == 'autonomy':
        if args.mode != 'status':
            if not args.by or not args.ref:
                ap.error('autonomy on/off needs --by and --ref')
            acts = [x.strip() for x in args.acts.split(',')] if args.acts else None
            AU.set_enabled(args.mode == 'on', args.by, args.ref, acts)
        print(json.dumps({k: v for k, v in AU.view().items() if k != 'bundles'}, default=str, indent=1))
        return 0
    if args.cmd == 'stop':
        from . import promote as PR
        PR.stop_path().write_text(json.dumps({'why': args.why, 'at': time.time()}) + '\n')
        AU.journal({'act': 'STOP', 'why': args.why})
        print(f'{PR.stop_path()} written: no autonomous act; armed load.sh / undo.sh abort before touching anything')
        return 0
    if args.cmd == 'resume':
        from . import promote as PR
        PR.stop_path().unlink(missing_ok=True)
        AU.journal({'act': 'resume', 'by': args.by, 'ref': args.ref})
        print('STOP removed')
        return 0
    loop = real_loop()
    if args.cmd == 'load-now':
        # Boris 2026-12-03 "load right now": the approved bundle's loader at once, not after a submission (the round in
        # progress is cut short); the bundle is rebuilt first when its loader template is older
        from pathlib import Path as _P
        from . import promote as PR, livelog as LLG
        vals, _n, _i = loop.state(args.cycle)
        pr = vals.get('promotion') or {}
        if not pr:
            raise SystemExit(f'{args.cycle}: no promoted bundle')
        bj = json.loads((_P(pr['dir']) / 'bundle.json').read_text())
        if bj.get('template') != PR.TEMPLATE:
            vals, _n, _i = loop.repromote(args.cycle, f'load-now: the loader template v{PR.TEMPLATE}')
            pr = vals.get('promotion') or {}
        d = _P(pr['dir'])
        if (d / 'loaded.json').exists():
            raise SystemExit('already loaded')
        if any(AU.alive(a) for a in AU.arms(d)):
            raise SystemExit('a loader is armed already')
        rnd = LLG.current_round() or {}
        if (rnd.get('posts') or rnd.get('submitted')) and not args.force:
            # 2026-12-03 08:48Z: a restart after the round's first early post forfeits the rest of that round -- the
            # restarted miner skips a round it submitted to, and a resubmission is refused while the platform quotes no fee
            raise SystemExit(f'the round {rnd.get("round")} already has our submission: a restart now forfeits the rest '
                             'of it (the restarted miner cannot resubmit). Load after its submission, or pass --force.')
        rec = AU.spawn(d, 'load', rnd.get('round') or 'now', now_mode=True)
        AU.journal({'act': 'load-now', 'cycle': args.cycle, 'bundle': pr.get('bundle_id'), 'target': rnd.get('round'),
                    'by': args.by, 'ref': args.ref, 'pid': rec['pid'], 'log': rec['log']})
        print(json.dumps({'bundle': pr.get('bundle_id'), 'log': rec['log'], 'pid': rec['pid']}, indent=1))
        return 0
    if args.cmd == 'end-trial':
        from . import promote as PR
        vals, _n, _i = loop.state(args.cycle)
        rb = PR.end_trial(vals, args.by, args.ref)
        AU.journal({'act': 'end-trial', 'cycle': args.cycle, 'by': args.by, 'ref': args.ref})
        print(json.dumps(rb, default=str, indent=1))
        return 0
    if args.cmd == 'revise-build':
        from .build import Builder
        from .cbudget import CBudget
        r = Builder(loop.deps.sessions, budget=CBudget(loop.deps.sessions.gov)).revise(loop, args.cycle, args.why)
        AU.journal({'act': 'build-revise', 'cycle': args.cycle, 'why': args.why})
        print(json.dumps(r, default=str, indent=1))
        return 0
    if args.cmd == 'tick':
        from .build import Builder
        from .cbudget import CBudget
        builder = Builder(loop.deps.sessions, budget=CBudget(loop.deps.sessions.gov))
        from .mapper import PeakMapper

        def _auto(lp, reg):
            out = AU.run(lp, reg, builder=builder)
            if AU.settings().get('map'):
                try:                                    # C's peak mapping when C is free (the governor decides)
                    out['map'] = PeakMapper(MAP_TREE, 18, CBudget(loop.deps.sessions.gov)).tick()
                except Exception as e:  # noqa: BLE001 -- mapping never stops the loop
                    out['map'] = {'state': 'error', 'why': f'{type(e).__name__}: {e}'}
            return out
        tick(loop, since=args.since, max_captures=args.captures, autonomy=_auto)
    elif args.cmd == 'status':
        for cid in sorted(registry()):
            vals, nxt, ints = loop.state(cid)
            print(f'{cid}: {vals.get("status")}' + (f' -- waits: {vals["wait"]}' if vals.get('wait') else '')
                  + (' -- APPROVAL PENDING' if ints else '') + (f' -- closed: {vals["closed"]["why"]}' if vals.get('closed') else ''))
            if ints:
                i = ints[0]
                print(f'    approve: {json.dumps({k: i.get(k) for k in ("proposal_id", "role", "change", "review")}, default=str)[:600]}')
            pr = vals.get('promotion') or {}
            if pr and not (vals.get('observation') or {}).get('final'):
                print(f'    bundle {pr.get("bundle_id")}: {pr.get("arm")}')
    elif args.cmd == 'show':
        vals, nxt, ints = loop.state(args.cycle)
        print(json.dumps({'state': vals, 'next': nxt, 'interrupts': ints}, default=str, indent=1))
    elif args.cmd == 'redo':
        vals, nxt, ints = loop.redo(args.cycle, args.step, args.why)
        print(json.dumps({'status': vals.get('status'), 'wait': vals.get('wait')}, default=str, indent=1))
    elif args.cmd == 'built':
        sw = dict(x.split('=', 1) for x in args.switch)
        vals, nxt, ints = loop.built(args.cycle, args.commit, args.tree, sw)
        print(json.dumps({'status': vals.get('status'), 'wait': vals.get('wait')}, default=str, indent=1))
    elif args.cmd == 'reopen':
        vals, nxt, ints = loop.reopen(args.cycle, args.why)
        print(json.dumps({'status': vals.get('status'), 'wait': vals.get('wait')}, default=str, indent=1))
    elif args.cmd == 'close':
        vals, nxt, ints = loop.close_defect(args.cycle, args.defect)
        reg = registry()
        if args.cycle in reg:
            reg[args.cycle]['defect'] = args.defect
            save_registry(reg)
        print(json.dumps({'status': vals.get('status'), 'closed': vals.get('closed')}, default=str, indent=1))
    else:
        vals, nxt, ints = loop.decide(args.cycle, args.cmd == 'approve', args.by, args.ref)
        print(json.dumps({'status': vals.get('status'), 'approval': vals.get('approval'), 'next': nxt}, default=str, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())
