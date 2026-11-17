"""The controller loop run in the foreground of a main session (bounded): the pm2 daemon start is not allowed from
here. Same work as run_controller.py: intake, the replay queue (one pair at a time), one tick a minute."""
import sys
import time
from sa_auto import intake, replay
from sa_auto.adapters.confirm_c import ConfirmCAdapter, CoverageCAdapter, DiscoveryCAdapter, ReplayPairCAdapter
from sa_auto.adapters.ctest import CTestAdapter
from sa_auto.controller import Controller
from sa_auto.governor import Governor
from sa_auto.review import Sessions
from sa_auto.store import Store

limit_s = float(sys.argv[1]) if len(sys.argv) > 1 else 6900
st = Store(); gov = Governor(st)
ctl = Controller(st, gov, {'confirm_c': ConfirmCAdapter(), 'discovery_c': DiscoveryCAdapter(), 'ctest': CTestAdapter(),
                           'replay_pair_c': ReplayPairCAdapter(), 'coverage_c': CoverageCAdapter()},
                 sessions=Sessions('claude', governor=gov), owner=f'supervised-main-session:{int(time.time())}')
t_end = time.time() + limit_s
last = None
while time.time() < t_end:
    now = lambda: time.strftime('%H:%M:%SZ', time.gmtime())
    try:
        for rid, what in intake.ingest(st, ctl):
            print(now(), 'intake', rid, what, flush=True)
        q = replay.next_plan(st, ctl)
        if q:
            print(now(), 'replay queue:', q[0], q[1], flush=True)
        acted = ctl.tick()
    except Exception as e:                                               # noqa: BLE001
        print(now(), 'TICK FAULT', type(e).__name__, str(e)[:300], flush=True)
        time.sleep(60)
        continue
    for x, a in acted:
        print(now(), x, a, flush=True)
    while ctl.log:
        print('   ', ctl.log.pop(0)[:260], flush=True)
    act = st.list_experiments(active_only=True)
    snap = {e['id']: (e['state'], (e['rec'].get('waiting') or '')[:90], e['rec'].get('yield_strikes')) for e in act}
    if snap != last:
        print(now(), snap, flush=True)
        last = snap
    if (time.time() + 60 > t_end) and not any(e['state'] in ('RESERVED', 'RUNNING', 'VALIDATING', 'REVIEWING') for e in act):
        break
    time.sleep(60)
print('LOOP END', time.strftime('%H:%M:%SZ', time.gmtime()), flush=True)
