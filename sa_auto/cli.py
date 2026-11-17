"""sa_auto command line.

    python -m sa_auto.cli report                       the dashboard (also written to reports/latest.md)
    python -m sa_auto.cli tick [--adapter replay ...]  one controller tick
    python -m sa_auto.cli pause|resume|cancel EXP [--why ...]
    python -m sa_auto.cli authorize --scope activate_bundle --subject BUNDLE --by NAME --ref "quote" [--standing]
                                                       (a HUMAN records an authorization; code never does)
    python -m sa_auto.cli audit ROUND_KEY              read-only audit of the running agent's records for one round
    python -m sa_auto.cli show EXP                     one experiment record with its history
"""
import argparse
import json
import sys

from . import config as C
from .governor import Governor
from .store import Store


def main(argv=None):
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest='cmd', required=True)
    sp.add_parser('report')
    s = sp.add_parser('show')
    s.add_argument('exp')
    for c in ('pause', 'resume', 'cancel'):
        s = sp.add_parser(c)
        s.add_argument('exp')
        s.add_argument('--why', default='by hand')
    s = sp.add_parser('authorize')
    s.add_argument('--scope', required=True)
    s.add_argument('--subject')
    s.add_argument('--by', required=True)
    s.add_argument('--ref', required=True)
    s.add_argument('--standing', action='store_true')
    s.add_argument('--kinds', default='')
    s = sp.add_parser('audit')
    s.add_argument('round_key')
    s = sp.add_parser('calibrate', help='submit a CALIBRATION experiment for revealed round(s) (live-only instrument)')
    s.add_argument('round_keys', nargs='+')
    s.add_argument('--suffix', default='', help='a new experiment id for a round calibrated before (e.g. after a fix)')
    s = sp.add_parser('coverage', help='queue the coverage test (Boris 11-17) on revealed rounds')
    s.add_argument('round_keys', nargs='+')
    s.add_argument('--suffix', default='')
    s.add_argument('--hours', type=float, default=None, help='search hours per run (Boris 11-17: 4)')
    s = sp.add_parser('fieldmatch', help='queue the field-match search (Boris 11-17 option 1) on revealed rounds')
    s.add_argument('round_keys', nargs='+')
    s.add_argument('--hours', type=float, default=None)
    s = sp.add_parser('request', help='the search agent files a C experiment request (validated, then queued)')
    s.add_argument('file')
    a = ap.parse_args(argv)
    C.ensure_dirs()
    st = Store()
    gov = Governor(st)
    if a.cmd == 'report':
        from .dashboard import report
        txt = report(st, gov)
        (C.REPORTS / 'latest.md').write_text(txt)
        print(txt)
    elif a.cmd == 'show':
        e = st.get(a.exp)
        print(json.dumps({'experiment': e, 'history': st.history(a.exp), 'artifacts': st.artifacts(a.exp)},
                         indent=1, default=str))
    elif a.cmd in ('pause', 'resume', 'cancel'):
        from .controller import Controller
        ctl = Controller(st, gov, adapters={})
        getattr(ctl, a.cmd)(a.exp, *( [a.why] if a.cmd != 'resume' else []))
        print(a.cmd, a.exp, st.get(a.exp)['state'])
    elif a.cmd == 'authorize':
        aid = st.put_authorization(a.scope, a.subject, a.by, a.ref, a.standing,
                                   {'kinds': [k for k in a.kinds.split(',') if k]})
        print('authorization', aid)
    elif a.cmd == 'audit':
        from .audit import round_audit
        k = a.round_key
        print(json.dumps(round_audit(f'/mnt/work/minos/smac3/{k}/trials.jsonl',
                                     str(C.SA_HOME / 'log' / 'proposals.jsonl'), k,
                                     digest_path=str(C.SA_HOME / 'knowledge' / 'rounds' / f'{k}.json'),
                                     rules_path=str(C.SA_HOME / 'knowledge' / 'rules.json')), indent=1))
    elif a.cmd == 'request':
        from . import intake
        req = json.loads(open(a.file).read())
        plan, why = intake.validate_request(req, gov.profile)
        if plan is None:
            print('REFUSED:', why)
            return 2
        d = intake.inbox_dir()
        tmp = d / f'.{req["request_id"]}.tmp'
        tmp.write_text(json.dumps(req, indent=1))
        import os as _os
        _os.replace(tmp, d / f'{req["request_id"]}.json')
        print(f'QUEUED {req["request_id"]}: {plan["objective"]} on {plan["round_key"]}, {plan["resources"]["hours"]} h, '
              f'{plan["resources"]["inflight"]} in flight; it runs when C is free (one experiment at a time) and is '
              'reviewed by an independent Opus session')
    elif a.cmd == 'coverage':
        from .controller import Controller
        from . import coverage as CV
        ctl = Controller(st, gov, adapters={})
        for k in a.round_keys:
            exp_id = f'XCOV{a.suffix}_{k[6:14]}'
            if st.get(exp_id):
                print(exp_id, 'exists:', st.get(exp_id)['state'])
                continue
            plan = (CV.build_plan(k, exp_id, hours=a.hours) if a.hours else CV.build_plan(k, exp_id))
            x = ctl.submit(f'COVERAGE {k}: does any config inside our own {len(plan["areas"])} promising areas reach '
                           f'the winner\'s published {plan["winner_score"]:.4f} when searched densely (ours '
                           f'{plan["ours_published"]})?', plan, mode='DISCOVERY', exp_id=exp_id)
            print(x, 'PLANNED:', len(plan['areas']), 'areas, centres',
                  [round(ar['centre_score'], 3) for ar in plan['areas']], 'members',
                  [ar['n_members'] for ar in plan['areas']], 'winner', plan['winner_score'], 'ours',
                  plan['ours_published'])
    elif a.cmd == 'fieldmatch':
        from .controller import Controller
        from . import fieldmatch as FM
        ctl = Controller(st, gov, adapters={})
        for k in a.round_keys:
            exp_id = f'XFM2_{k[6:14]}'
            if st.get(exp_id):
                print(exp_id, 'exists:', st.get(exp_id)['state'])
                continue
            plan = FM.build_plan(k, exp_id, hours=a.hours) if a.hours else FM.build_plan(k, exp_id)
            x = ctl.submit(f'FIELD MATCH {k}: does a config in the full space reproduce the winner\'s published call set '
                           f'(score {plan["winner_score"]:.4f}, first submitted {plan["winner_submitted_at"]})?', plan,
                           mode='DISCOVERY', exp_id=exp_id)
            print(x, 'PLANNED: winner', plan['winner_score'], 'first at', plan['winner_submitted_at'], 'ours',
                  plan['ours_published'], 'hours', plan['resources']['hours'])
    elif a.cmd == 'calibrate':
        from .controller import Controller
        from . import calibration as CAL
        ctl = Controller(st, gov, adapters={})
        for k in a.round_keys:
            exp_id = f'XCAL_{k[6:14]}{a.suffix}'
            if st.get(exp_id):
                print(exp_id, 'exists:', st.get(exp_id)['state'])
                continue
            dest = C.EXPERIMENTS / exp_id / 'live_variant'
            cal = CAL.build(k, C.CTESTS / 'data' / f'sa_{k[6:14]}', f'/mnt/work/minos/truth/{k}',
                            f'/mnt/work/minos/smac3/{k}/trials.jsonl', dest)
            plan = {'kind': 'calibration', 'round_key': k, 'adapter': 'confirm_c', 'mode': 'CALIBRATION',
                    'role': 'calibration', 'calibration': cal, 'local_variant': str(dest),
                    'resources': {'hours': 0.5, 'inflight': 4, 'evals': 10, 'cpu_threads': 8, 'ram_gb': 16},
                    'criteria': {'metric': 'calibration_reproduced', 'accept_at_least': 1.0, 'reject_below': 1.0,
                                 'min_scored': 1},
                    'reject_conditions': ['the INSTRUMENT check on the live variant fails (profile or score differs '
                                          'from our live row)', 'the harness never reaches the INSTRUMENT line'],
                    'expected': {'calibration_reproduced': 1.0, 'live_score': cal['live_score'],
                                 'note': 'our submitted config re-scored on the recovered key at the live T must equal '
                                         'our in-round live score exactly'},
                    'author': 'main-session (Boris "okay" 2026-11-16: the calibration run first)'}
            x = ctl.submit(f'the live-only confirmation instrument reproduces our live score on {k}', plan,
                           mode='CALIBRATION', exp_id=exp_id)
            print(x, 'PLANNED: live T', round(cal['live_T'], 3), 'published T', cal['published_T'], 'live score',
                  cal['live_score'], 'published', cal['published_score'])
    return 0


if __name__ == '__main__':
    sys.exit(main())
