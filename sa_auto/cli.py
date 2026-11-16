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
    return 0


if __name__ == '__main__':
    sys.exit(main())
