"""The controller process (pm2 sa-auto-controller): one tick a minute with the production adapters and Opus sessions.

Refuses to start unless the system is ACTIVE with a valid approved budget profile. Stop: touch state/STOP_CONTROLLER
(or pm2 stop sa-auto-controller); in-flight C runs are reconciled by their stable ids on the next start.
"""
import sys
import time
import traceback

from . import config as C
from .adapters.confirm_c import ConfirmCAdapter, CoverageCAdapter, DiscoveryCAdapter, ReplayPairCAdapter
from . import replay
from . import intake
from .adapters.ctest import CTestAdapter
from .controller import Controller
from .governor import Governor
from .review import Sessions
from .store import Store


def main(period_s=60):
    C.ensure_dirs()
    log = open(C.STATE / 'controller.log', 'a', buffering=1)

    def say(m):
        log.write(f'{time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())} {m}\n')

    st = Store()
    gov = Governor(st)
    if not C.is_active() or gov.profile is None:
        say(f'not starting: active={C.is_active()} profile problems={gov.problems}')
        return 2
    ctl = Controller(st, gov, {'confirm_c': ConfirmCAdapter(), 'discovery_c': DiscoveryCAdapter(), 'ctest': CTestAdapter(),
                               'replay_pair_c': ReplayPairCAdapter(), 'coverage_c': CoverageCAdapter()},
                     sessions=Sessions('claude', governor=gov), owner=f'sa-auto-controller:{id(st)}')
    say(f'started; profile {gov.profile.get("approval_ref")}')
    while not (C.STATE / 'STOP_CONTROLLER').exists() and C.is_active():
        try:
            for rid, what in intake.ingest(st, ctl):
                say(f'intake {rid}: {what}')
            q = replay.next_plan(st, ctl)                      # at most one replay pair in flight
            if q:
                say(f'replay queue: {q[0]} ({q[1]})')
            acted = ctl.tick()
            for x, a in acted:
                say(f'{x} {a}')
            while ctl.log:
                say(ctl.log.pop(0))
        except Exception as e:                                          # noqa: BLE001
            say(f'tick fault {type(e).__name__}: {e}\n{traceback.format_exc()[-1500:]}')
        time.sleep(period_s)
    say('stopping (STOP_CONTROLLER or ACTIVE removed)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
