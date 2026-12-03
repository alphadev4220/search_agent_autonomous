"""PROMOTE and OBSERVE: the policy loop's last steps (Boris 2026-12-02: "An approved policy version loads after a
submission. Fresh published margins and outright wins determine whether it stays."; 2026-12-03: "I want the langgraph
agent do everything without me" -- sa_auto/policy/autonomy.py arms what an operator armed before).

PROMOTE (after an approval): an env change -- or a built code change's switch -- becomes a BUNDLE: policy/bundles/PB_<id>/
with bundle.json, load.sh and undo.sh. Armed (by the autonomy or an operator) as
    TARGET_ROUND=<round start, e.g. 2026-12-03T01:30> bash load.sh
it waits for that round's submission, checks its guards under the deploy agent's lock, backs up .env, fast-forwards the
live tree when the change needs newer code, writes the settings, restarts the miner with MINOS_ALLOW_RESUBMIT=0 and
records loaded.json. policy/STOP stops every armed script before it touches anything.
OBSERVE: once loaded.json exists, the TRIAL rounds (started after the restart, the change's settings in their live
environment, published scores in) against the BASELINE (the last scored rounds before it): outright wins first, then the
mean margin against the best competing miner. N_TRIAL rounds -> KEEP, or ROLLBACK through undo.sh. TRIPWIRES roll back
before that: a finished round with no submission, no round for STALL_MIN, a crashing miner (undo at once), two trial
rounds below the baseline's worst margin, a trial round the platform scored without us (undo after a submission). A
ROLLBACK, once decided, is written to rollback.json and stands; the observation is final when undone.json exists.
"""
import hashlib
import json
import subprocess
import time
from pathlib import Path

from .. import config as C
from . import capture as CP

LIVE = Path('/mnt/work/minos_subnet')
N_TRIAL = 6
N_BASE = 6
STALL_MIN = 100.0              # no round logged for this long after the load (rounds every 72 min): the miner stalled
CRASH_RESTARTS = 3             # pm2 restarts of the miner since the load that make a crash loop
BAD_ROUNDS = 2                 # trial rounds below the baseline's worst margin that roll back before the verdict


def bundles_dir():
    return C.ROOT / 'policy' / 'bundles'


def stop_path():
    return C.ROOT / 'policy' / 'STOP'


def _git(*args):
    r = subprocess.run(['git', '-C', str(LIVE)] + list(args), capture_output=True, text=True)
    return r.returncode, r.stdout.strip()


def reads_all(commit, env):
    from .replay import has_consumer
    return all(has_consumer(commit, k) for k in env)


#: the template generation of load.sh / undo.sh: a bundle written by an older one is re-promoted before it is armed
TEMPLATE = 4

LOAD_SH = r'''#!/bin/bash
# load.sh -- policy bundle @BID@ (policy loop cycle @CYCLE@, proposal @PID@), approved by @BY@: "@REF@".
# The change: @ENV_TEXT@
# Live tree @FROM@ -> @TO@ on @BRANCH@ (ff-only when they differ). ONE restart with MINOS_ALLOW_RESUBMIT=0 right after the
# TARGET round's submission (and Miracle's post), under the deploy agent's lock. Nothing is touched when a guard fails
# or @STOP@ exists. THE TRIAL PROTOCOL: it loads only with the frozen record protocol.json (sha256 @PROTO@): @NTRIAL@
# rounds, the baseline and the rejection conditions the evaluator applies. Writes loaded.json. Undo: undo.sh. Template v@TV@.
# LOAD_NOW=1 (Boris 2026-12-03 "load right now"): no wait for a submission -- the round in progress is cut short; every
# guard, the lock, the .env backup and MINOS_ALLOW_RESUBMIT=0 stay.
set -u
TARGET=${TARGET_ROUND:?}; NOW=${LOAD_NOW:-0}; R=/mnt/work/minos_subnet; L=/root/.pm2/logs/minos-miner-out.log; ML=/root/.pm2/logs/miner-miracle02-out.log
FROM=@FROM@; TO=@TO@; BRANCH=@BRANCH@; B=@DIR@; STOP=@STOP@; LOCK=/mnt/work/deploy_agent/deploy.lock; PROTO=@PROTO@
PM2=/usr/bin/pm2; PM2DIR=$(dirname "$(readlink -f $PM2)")
say() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }
ev() { tail -c 8000000 $L | grep -a -E 'Submission ID:|Round ID:' | tail -2; }
stopped() { if [ -e "$STOP" ]; then say "ABORT: $STOP exists -- nothing changed"; exit 2; fi; }
pm2s() { (cd / && env -i HOME=/root LANG=C.UTF-8 PATH=$PM2DIR:/usr/local/bin:/usr/bin:/bin timeout 60 $PM2 jlist 8>&- 2>/dev/null) | python3 -c 'import json,sys
d=json.loads(sys.stdin.read()); a=[x for x in d if x.get("name")=="ap_thread"]
print(*((a[0]["pid"], a[0]["pm2_env"]["status"], a[0]["pm2_env"]["restart_time"]) if a else ("?","missing","?")))'; }
TGT_T=$(date -u -d "${TARGET/T/ }:00 UTC" +%s); NEXT=$((TGT_T + 72*60))
read -r OLD_PID OLD_ST OLD_RT < <(pm2s)
proto_ok() { [ "$(sha256sum "$B/protocol.json" 2>/dev/null | cut -c1-64)" = "$PROTO" ]; }
proto_ok || { say "ABORT: protocol.json is missing or not the frozen record $PROTO -- nothing changed"; exit 2; }
say "ARMED (now=$NOW) for the $TARGET round's submission; ap_thread $OLD_PID $OLD_ST restarts $OLD_RT; next round ~$(date -u -d @$NEXT +%H:%M:%SZ)"
if [ "$NOW" = 1 ]; then say "LOAD_NOW: no wait for a submission -- the round in progress is cut short"; fi
while [ "$NOW" != 1 ]; do
  stopped
  [ "$(date -u +%s)" -gt $((NEXT + 120)) ] && { say "ABORT: no submission of $TARGET in time -- nothing changed"; exit 2; }
  last2=$(ev); prev=$(echo "$last2" | head -1); last=$(echo "$last2" | tail -1)
  if echo "$last" | grep -q 'Submission ID:' && echo "$prev" | grep -q "Round ID: $TARGET"; then break; fi
  if echo "$last" | grep -q 'Round ID:' && ! echo "$last" | grep -q "Round ID: $TARGET"; then say "ABORT: a later round started ($last) -- nothing changed"; exit 2; fi
  sleep 2
done
if [ "$NOW" != 1 ]; then
SUB_T=$(date -u -d "$(echo "$last" | cut -c1-26)" +%s); say "SUBMISSION seen: $(echo "$last" | sed 's/  */ /g')"
for i in $(seq 1 25); do
  mpost=$(tail -c 2000000 $ML | grep -a -E '^[0-9T:-]+Z (submit OK|mirror: round end)' | tail -1)
  mt=$(date -u -d "$(echo "$mpost" | cut -c1-20 | sed 's/T/ /; s/Z$/ UTC/')" +%s 2>/dev/null || echo 0)
  [ "$mt" -ge $((SUB_T - 120)) ] && { say "MIRACLE done: $(echo "$mpost" | cut -c1-80)"; break; }; sleep 2
done
lead=$((NEXT - $(date -u +%s))); [ $lead -ge 60 ] || { say "ABORT: only ${lead}s before the next round -- nothing changed"; exit 2; }
fi
exec 8>>$LOCK
flock -n 8 || { say "ABORT: $LOCK is held (a deploy is running) -- nothing changed"; exit 2; }
stopped
cd $R || exit 3
bad=0
HEAD_NOW=$(git rev-parse --short HEAD)
[ "$HEAD_NOW" = "$FROM" ] || { say "GUARD: HEAD is not $FROM (it is $HEAD_NOW)"; bad=1; }
[ -z "$(git status --porcelain)" ] || { say "GUARD: live tree not clean"; bad=1; }
[ "$(git rev-parse --abbrev-ref HEAD)" = "$BRANCH" ] || { say "GUARD: branch is not $BRANCH"; bad=1; }
grep -q '^MINOS_ALLOW_RESUBMIT=0$' .env || { say "GUARD: RESUBMIT is not 0"; bad=1; }
proto_ok || { say "GUARD: protocol.json is not the frozen record $PROTO"; bad=1; }
DR=$(ps -eo pid=,comm=,args= | awk '$2 ~ /^python/ && $0 ~ /deploy_recovery\.py/ && $0 !~ /--check/ {print $1}'); [ -n "$DR" ] && { say "GUARD: deploy_recovery.py running ($DR)"; bad=1; }
read -r pid st rt < <(pm2s); [ "$pid" = "$OLD_PID" ] && [ "$st" = online ] || { say "GUARD: ap_thread changed ($pid $st)"; bad=1; }
if [ "$TO" != "$FROM" ]; then git cat-file -e "$TO^{commit}" 2>/dev/null && git merge-base --is-ancestor $FROM $TO || { say "GUARD: $TO missing or not a descendant of $FROM"; bad=1; }; fi
[ $bad -eq 0 ] || { say "ABORT: a guard failed -- nothing changed"; exit 2; }
BK=/mnt/work/deploy_agent/env_backups/$(date -u +%Y%m%dT%H%M%SZ)_@BID@.env; cp -p .env $BK && say "env backup $BK" || { say "ABORT: no .env backup -- nothing changed"; exit 3; }
if [ "$TO" != "$FROM" ]; then
  git -c gc.auto=0 merge --ff-only -q $TO 8>&- || { say "ABORT: merge --ff-only failed"; exit 3; }
  [ "$(git rev-parse --short HEAD)" = "$TO" ] && [ -z "$(git status --porcelain)" ] || { git -c gc.auto=0 reset -q --keep $FROM 8>&-; say "ABORT: tree not clean at $TO -- back at $FROM"; exit 3; }
  say "STEP tree $FROM -> $(git rev-parse --short HEAD)"
fi
python3 - "$B/bundle.json" .env <<'PYEOF' || { cp -p $BK .env; [ "$TO" != "$FROM" ] && git -c gc.auto=0 reset -q --keep $FROM 8>&-; say "ABORT: .env not written -- restored"; exit 3; }
import json, sys
b = json.load(open(sys.argv[1])); p = sys.argv[2]
lines = open(p).read().split('\n')
new = []
for k, v in b['env'].items():
    hit = [i for i, l in enumerate(lines) if l.startswith(k + '=')]
    for i in hit:
        lines[i] = f'{k}={v}'
    if not hit:
        new.append(f'{k}={v}')
if new:
    while lines and lines[-1] == '':
        lines.pop()
    lines += [f'# policy bundle {b["bundle_id"]} (cycle {b["cycle"]}, approved by {b["approved_by"]})'] + new + ['']
open(p, 'w').write('\n'.join(lines))
PYEOF
say "STEP .env: @ENV_TEXT@"
lead=$((NEXT - $(date -u +%s))); last=$(ev | tail -1)
if [ "$NOW" != 1 ] && { [ $lead -lt 45 ] || ! echo "$last" | grep -q 'Submission ID:'; }; then cp -p $BK .env; [ "$TO" != "$FROM" ] && git -c gc.auto=0 reset -q --keep $FROM 8>&-; say "ABORT before restart (lead ${lead}s) -- tree and .env restored"; exit 3; fi
T_RS=$(date -u +%H:%M:%SZ); RS_TS=$(date -u +%s)
(cd / && env -i HOME=/root LANG=C.UTF-8 PATH=$PM2DIR:/usr/local/bin:/usr/bin:/bin MINOS_ALLOW_RESUBMIT=0 timeout 120 $PM2 restart ap_thread 8>&- >/dev/null 2>&1); say "RESTART issued at $T_RS rc=$?"
for i in $(seq 1 45); do read -r pid st rt < <(pm2s); [ "$pid" != "$OLD_PID" ] && [ "$st" = online ] && break; sleep 2; done
say "VERIFY pm2: ap_thread $OLD_PID -> $pid $st, restarts $OLD_RT -> $rt"
MP=; for i in $(seq 1 30); do MP=$(pgrep -P $pid -f 'neurons\.miner' | head -1); [ -n "$MP" ] && break; sleep 2; done
ENVSEEN=$(tr '\0' '\n' < /proc/$MP/environ 2>/dev/null | grep -E '^(MINOS_ALLOW_RESUBMIT|@KEYS_RE@)=' | tr '\n' ' ')
say "VERIFY miner pid $MP environ: $ENVSEEN"
ENVSEEN="$ENVSEEN" T_RS="$T_RS" RS_TS="$RS_TS" TARGET="$TARGET" FROM="$FROM" TO_NOW="$(git rev-parse --short HEAD)" BK="$BK" B="$B" \
  PID_NEW="$pid" ST_NEW="$st" RT_NEW="$rt" MP="$MP" PROTO="$PROTO" python3 - <<'PYEOF2'
import json, os, time
e = os.environ
num = lambda x: int(x) if str(x).isdigit() else None
json.dump({'ts': time.time(), 'restart': e['T_RS'], 'restart_ts': float(e['RS_TS']), 'target_round': e['TARGET'],
           'from': e['FROM'], 'to': e['TO_NOW'], 'env_backup': e['BK'], 'environ': e['ENVSEEN'],
           'pid': num(e['PID_NEW']), 'status': e['ST_NEW'], 'pm2_restarts': num(e['RT_NEW']), 'miner_pid': num(e['MP']),
           'protocol_file_sha256': e['PROTO'], 'template': @TV@}, open(e['B'] + '/loaded.json', 'w'), indent=1)
PYEOF2
say "DONE: policy bundle @BID@ loaded (the loop judges the next @NTRIAL@ rounds by protocol.json $PROTO)"
'''

UNDO_SH = r'''#!/bin/bash
# undo.sh -- roll back policy bundle @BID@: each of its settings back to the value it had before load.sh (load.sh's .env
# backup; a setting the backup lacks is removed -- every other line of .env stays as it is now), the live tree back to
# @FROM@ only while it still stands at @TO@ (a tree moved since is left as it is: the settings are off), then ONE restart
# with MINOS_ALLOW_RESUBMIT=0 -- right after the TARGET round's submission, or at once with UNDO_NOW=1 (the miner crash-
# loops or misses its submissions: there is no round to protect). Under the deploy agent's lock; nothing is touched when
# @STOP@ exists. Writes undone.json. Run as: TARGET_ROUND=<round start> [UNDO_NOW=1] bash undo.sh. Template v@TV@.
set -u
TARGET=${TARGET_ROUND:?}; NOW=${UNDO_NOW:-0}; R=/mnt/work/minos_subnet; L=/root/.pm2/logs/minos-miner-out.log
B=@DIR@; FROM=@FROM@; TO=@TO@; STOP=@STOP@; LOCK=/mnt/work/deploy_agent/deploy.lock
PM2=/usr/bin/pm2; PM2DIR=$(dirname "$(readlink -f $PM2)")
say() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }
ev() { tail -c 8000000 $L | grep -a -E 'Submission ID:|Round ID:' | tail -2; }
stopped() { if [ -e "$STOP" ]; then say "ABORT: $STOP exists -- nothing changed"; exit 2; fi; }
pm2s() { (cd / && env -i HOME=/root LANG=C.UTF-8 PATH=$PM2DIR:/usr/local/bin:/usr/bin:/bin timeout 60 $PM2 jlist 8>&- 2>/dev/null) | python3 -c 'import json,sys
d=json.loads(sys.stdin.read()); a=[x for x in d if x.get("name")=="ap_thread"]
print(*((a[0]["pid"], a[0]["pm2_env"]["status"], a[0]["pm2_env"]["restart_time"]) if a else ("?","missing","?")))'; }
stopped
[ -f $B/loaded.json ] || { say "ABORT: the bundle was never loaded"; exit 2; }
[ -f $B/undone.json ] && { say "ABORT: already rolled back"; exit 2; }
BK=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['env_backup'])" $B/loaded.json)
[ -f "$BK" ] || { say "ABORT: the .env backup $BK is missing"; exit 2; }
TGT_T=$(date -u -d "${TARGET/T/ }:00 UTC" +%s); NEXT=$((TGT_T + 72*60))
say "ARMED (now=$NOW) for the $TARGET round"
if [ "$NOW" != 1 ]; then
  while :; do
    stopped
    [ "$(date -u +%s)" -gt $((NEXT + 120)) ] && { say "ABORT: no submission of $TARGET in time -- nothing changed"; exit 2; }
    last2=$(ev); prev=$(echo "$last2" | head -1); last=$(echo "$last2" | tail -1)
    if echo "$last" | grep -q 'Submission ID:' && echo "$prev" | grep -q "Round ID: $TARGET"; then break; fi
    if echo "$last" | grep -q 'Round ID:' && ! echo "$last" | grep -q "Round ID: $TARGET"; then say "ABORT: a later round started ($last) -- nothing changed"; exit 2; fi
    sleep 2
  done
  say "SUBMISSION seen: $(echo "$last" | sed 's/  */ /g')"
  lead=$((NEXT - $(date -u +%s))); [ $lead -ge 60 ] || { say "ABORT: only ${lead}s before the next round -- nothing changed"; exit 2; }
fi
exec 8>>$LOCK
if [ "$NOW" = 1 ]; then flock -w 900 8; else flock -n 8; fi || { say "ABORT: $LOCK is held (a deploy is running) -- nothing changed"; exit 2; }
stopped
read -r OLD_PID OLD_ST OLD_RT < <(pm2s)
cd $R || exit 3
grep -q '^MINOS_ALLOW_RESUBMIT=0$' .env || { say "ABORT: RESUBMIT is not 0 -- nothing changed"; exit 2; }
cp -p .env $B/env_at_undo.env || { say "ABORT: no copy of .env -- nothing changed"; exit 3; }
python3 - "$B/bundle.json" "$BK" .env <<'PYEOF' || { cp -p $B/env_at_undo.env .env; say "ABORT: .env not restored -- left as it was"; exit 3; }
import json, sys
b = json.load(open(sys.argv[1])); bk = open(sys.argv[2]).read().split('\n'); p = sys.argv[3]
lines = open(p).read().split('\n')
for k in b['env']:
    old = [l.split('=', 1)[1] for l in bk if l.startswith(k + '=')]
    if old:
        lines = [f'{k}={old[-1]}' if l.startswith(k + '=') else l for l in lines]
    else:
        lines = [l for l in lines if not l.startswith(k + '=')]
tag = f'# policy bundle {b["bundle_id"]} '
lines = [l for l in lines if not l.startswith(tag)]
while len(lines) > 1 and lines[-1] == '' and lines[-2] == '':
    lines.pop()
open(p, 'w').write('\n'.join(lines))
PYEOF
say "STEP .env: the bundle's settings restored from $BK"
HEAD_NOW=$(git rev-parse --short HEAD)
if [ "$TO" != "$FROM" ] && [ "$HEAD_NOW" = "$TO" ]; then
  git -c gc.auto=0 reset -q --keep $FROM 8>&- && say "STEP tree back at $FROM" || say "NOTE tree reset to $FROM failed: left at $HEAD_NOW (the settings are off)"
elif [ "$HEAD_NOW" != "$FROM" ]; then
  say "NOTE tree at $HEAD_NOW (moved since the load): left as it is -- the bundle's settings are off"
fi
T_RS=$(date -u +%H:%M:%SZ)
(cd / && env -i HOME=/root LANG=C.UTF-8 PATH=$PM2DIR:/usr/local/bin:/usr/bin:/bin MINOS_ALLOW_RESUBMIT=0 timeout 120 $PM2 restart ap_thread 8>&- >/dev/null 2>&1); say "RESTART issued at $T_RS rc=$?"
for i in $(seq 1 45); do read -r pid st rt < <(pm2s); [ "$pid" != "$OLD_PID" ] && [ "$st" = online ] && break; sleep 2; done
say "VERIFY pm2: ap_thread $OLD_PID -> $pid $st, restarts $OLD_RT -> $rt"
MP=; for i in $(seq 1 30); do MP=$(pgrep -P $pid -f 'neurons\.miner' | head -1); [ -n "$MP" ] && break; sleep 2; done
ENVSEEN=$(tr '\0' '\n' < /proc/$MP/environ 2>/dev/null | grep -E '^(MINOS_ALLOW_RESUBMIT|@KEYS_RE@)=' | tr '\n' ' ')
say "VERIFY miner pid $MP environ: $ENVSEEN"
ENVSEEN="$ENVSEEN" T_RS="$T_RS" TARGET="$TARGET" NOW="$NOW" TREE="$(git rev-parse --short HEAD)" B="$B" PID_NEW="$pid" \
  ST_NEW="$st" python3 - <<'PYEOF2'
import json, os, time
e = os.environ
json.dump({'ts': time.time(), 'restart': e['T_RS'], 'target_round': e['TARGET'], 'now': e['NOW'] == '1',
           'tree': e['TREE'], 'pid': e['PID_NEW'], 'status': e['ST_NEW'], 'environ': e['ENVSEEN']},
          open(e['B'] + '/undone.json', 'w'), indent=1)
PYEOF2
say "DONE: policy bundle @BID@ rolled back"
'''


def _fill(tpl, **kw):
    import re
    for k, v in kw.items():
        tpl = tpl.replace(f'@{k}@', str(v))
    left = re.findall(r'@[A-Z_]+@', tpl)
    if left:
        raise ValueError(f'unfilled placeholders {sorted(set(left))}')
    return tpl


def promote(s, replay_commit):
    """-> the promotion record, or {'wait': why}."""
    p = s['proposal']
    ch = p['policy_change']
    cand = (s.get('c_plan') or {}).get('candidate') or {}
    if ch.get('type') != 'env' and not cand.get('built_commit'):
        return {'wait': 'a code change: the builder\'s branch and its loader come first'}
    env = {k: str(v) for k, v in ((ch.get('env') if ch.get('type') == 'env' else cand.get('env_change')) or {}).items()}
    rc, live = _git('rev-parse', '--short', 'HEAD')
    rcb, branch = _git('rev-parse', '--abbrev-ref', 'HEAD')
    if rc != 0 or rcb != 0 or not branch or branch == 'HEAD':
        return {'wait': 'the live tree\'s HEAD or branch is unreadable'}
    to = live
    if cand.get('built_commit'):                              # a built code change: its commit, a fast-forward
        replay_commit = cand['built_commit']
    if cand.get('built_commit') or not reads_all(live, env):
        if not reads_all(replay_commit, env):
            return {'wait': f'no commit reads {sorted(env)} (live {live}, replay tree {replay_commit})'}
        if _git('merge-base', '--is-ancestor', live, replay_commit)[0] != 0:
            return {'wait': f'the replay tree {replay_commit} is not a fast-forward of the live tree {live}'}
        to = replay_commit
    bid = 'PB_' + p['proposal_id'][3:]
    from . import protocol as PT
    rec, why = PT.freeze(s, bid, env, live, to)
    if rec is None:
        return {'wait': f'no trial protocol: {why}'}
    d = bundles_dir() / bid
    d.mkdir(parents=True, exist_ok=True)
    (d / 'protocol.json').write_text(json.dumps(rec, indent=1, sort_keys=True))
    proto_file = hashlib.sha256((d / 'protocol.json').read_bytes()).hexdigest()
    n_trial = int(rec['trial']['rounds'])
    ap = s.get('approval') or {}
    bundle = {'bundle_id': bid, 'proposal_id': p['proposal_id'], 'cycle': s.get('cycle_id'), 'role': p.get('role'),
              'env': env, 'from_commit': live, 'to_commit': to, 'approved_by': ap.get('by'), 'approval_ref': ap.get('ref'),
              'approved_at': ap.get('at'), 'created': time.time(), 'state': 'STAGED', 'n_trial': n_trial,
              'branch': branch, 'template': TEMPLATE, 'protocol_sha256': rec['sha256'],
              'protocol_file_sha256': proto_file, 'incumbent': rec['incumbent']['version']}
    CP.write_json_atomic(d / 'bundle.json', bundle)
    env_text = ' '.join(f'{k}={v}' for k, v in env.items())
    keys_re = '|'.join(env)
    common = dict(BID=bid, CYCLE=s.get('cycle_id'), PID=p['proposal_id'], BY=ap.get('by'),
                  REF=str(ap.get('ref') or '').replace('"', "'").replace('\n', ' ')[:200], ENV_TEXT=env_text,
                  FROM=live, TO=to, BRANCH=branch, DIR=str(d), KEYS_RE=keys_re, NTRIAL=n_trial, STOP=str(stop_path()),
                  TV=TEMPLATE, PROTO=proto_file)
    (d / 'load.sh').write_text(_fill(LOAD_SH, **common))
    (d / 'undo.sh').write_text(_fill(UNDO_SH, **common))
    for f in ('load.sh', 'undo.sh'):
        (d / f).chmod(0o755)
    return {'bundle_id': bid, 'dir': str(d), 'loader': str(d / 'load.sh'), 'undo': str(d / 'undo.sh'), 'armed': False,
            'from_commit': live, 'to_commit': to, 'env': env, 'branch': branch, 'template': TEMPLATE,
            'protocol': str(d / 'protocol.json'), 'protocol_sha256': rec['sha256'], 'n_trial': n_trial,
            'arm': f'TARGET_ROUND=<round in progress> bash {d / "load.sh"} (the autonomy arms it; or an operator)'}


def _matches(cap, env):
    sw = ((cap.get('live') or {}).get('policy') or {}).get('switches') or {}
    return all(str(sw.get(k)) == str(v) for k, v in env.items())


def _summary(caps):
    out = []
    for c in caps:
        p = c.get('published') or {}
        out.append({'round': c.get('round_id'), 'margin': p.get('margin'), 'outcome': p.get('outcome'),
                    'rank': ((p.get('ours') or {}).get('apollo') or {}).get('rank')})
    return out


def _stats(rows):
    m = [r['margin'] for r in rows if r.get('margin') is not None]
    return {'n': len(rows), 'wins': sum(1 for r in rows if r.get('outcome') == 'win'),
            'ties': sum(1 for r in rows if r.get('outcome') == 'tie'),
            'mean_margin': (sum(m) / len(m)) if m else None}


class LiveProbe:
    """What OBSERVE reads of the live miner (read-only; tests inject their own)."""

    def rounds(self):
        from . import livelog
        try:
            return livelog.rounds()
        except OSError:
            return None

    def pm2(self):
        from . import livelog
        return livelog.pm2_state()

    def env(self, keys):
        from . import livelog
        return livelog.env_values(keys)

    def segment(self, round_hm):
        from . import livelog
        try:
            return livelog.segment(round_hm)
        except OSError:
            return None

    def rows(self, round_key):
        from . import protocol as PT
        return PT.done_rows(round_key)


def _json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def aborts(loaded, absent, rs, pm2, now):
    """The protocol's operational aborts (abort_if), never a judgment: [{'kind', 'why', 'now': undo at once?}]."""
    t0 = float(loaded.get('restart_ts') or loaded['ts'])
    trips = []
    if rs is not None:
        after = [r for r in rs if r['seen'] > t0]
        for r in after:
            if r['ended'] and not r['submitted'] and not r['posts']:
                trips.append({'kind': 'missed_submission', 'now': True,
                              'why': f'round {r["round"]} ended with no submission and no early post'})
        last = max([t0] + [r['seen'] for r in after])
        if now - last > STALL_MIN * 60:
            trips.append({'kind': 'stalled', 'now': True, 'why': f'no round logged for {(now - last) / 60:.0f} min'})
    st = (pm2 or {}).get('status')
    if st in ('errored', 'stopped', 'missing'):
        trips.append({'kind': 'crash', 'now': True, 'why': f'the miner is {st} in pm2'})
    elif st == 'online' and loaded.get('pm2_restarts') is not None and pm2.get('restarts') is not None \
            and int(pm2['restarts']) - int(loaded['pm2_restarts']) >= CRASH_RESTARTS:
        trips.append({'kind': 'crash_loop', 'now': True,
                      'why': f'{int(pm2["restarts"]) - int(loaded["pm2_restarts"])} pm2 restarts since the load'})
    for rid in absent:
        trips.append({'kind': 'not_scored', 'now': False, 'why': f'the platform scored {rid} without our submission'})
    return trips


CONFOUND_MAX = 3                 # trial-period rounds that ran another policy (identity mismatch): the trial is undone
MECH_PER_TICK = 2                # trial stores are ~1.5 GB: at most this many rounds' mechanics computed per tick
UNDECIDED_GRACE_H = 3.0          # a complete trial whose protocol still cannot be evaluated after this: ROLLBACK


def _mechanics(d, caps_after, rs, probe, now):
    """{round_key: mechanics} of the trial-period rounds that ended, computed once and cached in <bundle>/mechanics/."""
    from . import protocol as PT
    md = d / 'mechanics'
    md.mkdir(exist_ok=True)
    ended = {r['round'] for r in (rs or []) if r['ended']}
    out, budget = {}, MECH_PER_TICK
    for c in caps_after:
        f = md / f'{c["round_key"]}.json'
        m = _json(f)
        if m is None and str(c['round_id'])[:16] in ended and budget > 0:
            seg = probe.segment(str(c['round_id'])[:16])
            try:
                rows = probe.rows(c['round_key']) if seg is not None else None
            except OSError:
                rows = None
            if seg is not None and rows is not None:
                m = PT.mechanics(c, seg, rows)
                CP.write_json_atomic(f, m)
                budget -= 1
        if m is not None:
            out[c['round_key']] = m
    return out


def end_trial(s, by, ref, now=None):
    """An operator ends a loaded trial early (Boris 2026-12-03 "end it", to trial the peak portfolio): the decision is
    written as the trial's rollback -- the autonomy arms undo.sh for the round in progress (after its submission), and
    the cycle closes as ENDED EARLY, no verdict on the idea."""
    b = (s or {}).get('promotion') or {}
    d = Path(b.get('dir') or '')
    if not (d / 'loaded.json').exists():
        raise ValueError('no loaded trial to end')
    if (d / 'rollback.json').exists() or (d / 'undone.json').exists():
        raise ValueError('its rollback is decided already')
    rb = {'ts': time.time() if now is None else float(now), 'why': f'ENDED EARLY by {by}: {ref}', 'trips': [],
          'now': False, 'ended': {'by': by, 'ref': ref}}
    CP.write_json_atomic(d / 'rollback.json', rb)
    return rb


def observe(s, n_trial=None, n_base=None, probe=None, now=None):
    """The trial judged by ITS protocol record (protocol.json, the hash the loader loaded): its N rounds, its frozen
    baseline, its rejection conditions; the operational aborts undo at once. n_trial / n_base are not used (the record
    decides); kept for old callers."""
    from . import protocol as PT
    probe = probe or LiveProbe()
    now = time.time() if now is None else float(now)
    b = s['promotion']
    d = Path(b['dir'])
    loaded = _json(d / 'loaded.json')
    if not loaded:
        return {'final': False, 'why': f'waiting for {b["loader"]} to be armed for a round (the autonomy or an operator)'}
    rec, err = PT.load(d / 'protocol.json')
    if rec is None:
        return {'final': False, 'why': f'PROTOCOL: {err} -- the trial cannot be judged', 'need_attention': True}
    fsha = hashlib.sha256((d / 'protocol.json').read_bytes()).hexdigest()
    if loaded.get('protocol_file_sha256') != fsha:
        return {'final': False, 'need_attention': True,
                'why': 'PROTOCOL: protocol.json is not the record that was loaded -- the trial cannot be judged'}
    t0 = float(loaded.get('restart_ts') or loaded['ts'])
    expected = PT.expected_identity(rec)
    if expected is None:
        return {'final': False, 'need_attention': True,
                'why': 'PROTOCOL: the incumbent\'s manifest the record names is gone -- trial identity cannot be checked'}
    caps, absent = [], []
    for p in CP.captures_dir().glob('round_*.json'):
        c = _json(p)
        if not c:
            continue
        caps.append(c)
        pub = c.get('published') or {}
        if CP.is_final(pub) and pub.get('margin') is None and CP.t_of(c['round_id']) >= t0 \
                and 'apollo' not in (pub.get('ours') or {}):
            absent.append(c['round_id'])               # a COMPLETED round without us -- never a partial one
    caps.sort(key=lambda c: CP.t_of(c['round_id']))
    period = [c for c in caps if CP.t_of(c['round_id']) >= t0 and _matches(c, b['env'])]
    after, confounded = [], []
    for c in period:                  # every trial round bound to the trial's FULL identity, else confounded
        try:
            got = PT.identity_of(json.loads((Path(c.get('manifest') or '') / 'start.json').read_text()))
            diff = PT.identity_diff(expected, got)
        except (OSError, ValueError):
            diff = ['no round manifest']
        if diff:
            confounded.append({'round': c['round_id'], 'diff': diff})
        else:
            after.append(c)
    trial = [c for c in after if CP.is_final(c.get('published')) and (c.get('published') or {}).get('margin') is not None]
    tr = [{'round': c['round_id'], 'round_key': c['round_key'], 'margin': c['published']['margin'],
           'outcome': c['published'].get('outcome'),
           'rank': ((c['published'].get('ours') or {}).get('apollo') or {}).get('rank')} for c in trial]
    n_total = int(rec['trial']['rounds'])
    base = rec['baseline']
    rs = probe.rounds()
    mech = _mechanics(d, after[:n_total], rs, probe, now)
    ev = PT.evaluate(rec, tr, mech)
    st_t = _stats(tr[:n_total])
    rec_view = {'trial': tr[:n_total], 'baseline': base['rounds'], 'trial_stats': st_t,
                'baseline_stats': {'n': base['n'], 'wins': base['wins'], 'ties': None,
                                   'mean_margin': base['mean_margin']},
                'loaded_at': t0, 'protocol': {'sha256': rec['sha256'], 'rounds': n_total, 'evaluation': ev},
                'confounded': confounded, 'rule': rec['keep_if']}
    rb = _json(d / 'rollback.json') if (d / 'rollback.json').exists() else None
    if (d / 'undone.json').exists():
        return dict(rec_view, final=True, verdict='ROLLBACK', why=(rb or {}).get('why') or 'rolled back (undone.json)',
                    trips=(rb or {}).get('trips'), undone=_json(d / 'undone.json') or {}, undo=b['undo'])
    if rb is not None:
        return dict(rec_view, final=False, verdict='ROLLBACK', need_undo=True, undo_now=bool(rb.get('now')),
                    trips=rb.get('trips'), undo=b['undo'], why=f'ROLLBACK decided ({rb.get("why")}): waiting for undo.sh')
    env_now = probe.env(list(b['env']))
    if env_now is not None and any(str(env_now.get(k)) != str(v) for k, v in b['env'].items()):
        return dict(rec_view, final=True, verdict='INTERRUPTED', env_now=env_now,
                    why='the live .env no longer holds the bundle\'s settings (changed outside the loop)')
    trips = aborts(loaded, absent, rs, probe.pm2(), now)
    why = None
    if trips:
        why = 'abort: ' + '; '.join(t['why'] for t in trips)
    elif len(confounded) >= CONFOUND_MAX:
        why = (f'confounded: {len(confounded)} trial-period rounds ran another policy than the trial\'s -- '
               + ' | '.join(f'{x["round"][5:16]} {"; ".join(x["diff"])[:160]}' for x in confounded[-3:]))
    elif ev['verdict'] == 'ROLLBACK':
        held = [c for c in ev['conditions'] if c['holds'] is True]
        why = 'protocol: ' + '; '.join(f'({c["id"]}) {c["detail"]}' for c in held)
    elif ev['verdict'] == 'KEEP':
        return dict(rec_view, final=True, verdict='KEEP', undo=None,
                    meaning='NOT REJECTED by its protocol -- not a demonstrated score gain',
                    why=f'protocol: not rejected after {n_total} rounds (KEEP = no rejection condition fired; it is '
                        'not a demonstrated score gain): '
                        + '; '.join(f'({c["id"]}) {c["detail"]}' for c in ev['conditions']))
    elif len(tr) >= n_total:
        last_t = max(CP.t_of(r['round']) for r in tr[:n_total]) + 72 * 60
        if now - last_t > UNDECIDED_GRACE_H * 3600:
            open_ = [c for c in ev['conditions'] if c['holds'] is None]
            why = (f'protocol: UNKNOWN after {UNDECIDED_GRACE_H:g} h -- '
                   + '; '.join(f'({c["id"]}) {c["detail"]}' for c in open_)
                   + ' -- not kept (an unknown measurement is never a pass)')
    if why:
        rb = {'ts': now, 'why': why, 'trips': trips, 'now': any(t['now'] for t in trips),
              'conditions': ev['conditions']}
        CP.write_json_atomic(d / 'rollback.json', rb)
        return dict(rec_view, final=False, verdict='ROLLBACK', need_undo=True, undo_now=rb['now'], trips=trips,
                    undo=b['undo'], why=f'ROLLBACK decided ({why}): waiting for undo.sh')
    return dict(rec_view, final=False,
                why=f'{len(tr)} of {n_total} trial rounds scored (protocol {rec["sha256"][:12]})')
