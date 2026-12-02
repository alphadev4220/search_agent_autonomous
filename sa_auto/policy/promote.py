"""PROMOTE and OBSERVE: the policy loop's last steps (Boris 2026-12-02: "An approved policy version loads after a
submission. Fresh published margins and outright wins determine whether it stays.").

PROMOTE (after an operator's named approval): an env change becomes a BUNDLE -- policy/bundles/PB_<id>/ with
bundle.json, load.sh and undo.sh. Code never arms them: an operator runs
    TARGET_ROUND=<round start, e.g. 2026-12-03T01:30> bash load.sh
which waits for that round's submission, checks its guards, backs up .env, fast-forwards the live tree when the change
needs newer code (the replay tree's commit), writes the settings, restarts the miner with MINOS_ALLOW_RESUBMIT=0 and
records loaded.json. A code change waits for the builder's branch.
OBSERVE: once loaded.json exists, the TRIAL rounds (started after the load, the change's settings in their live
environment, published scores in) against the BASELINE (the last scored rounds before the load): outright wins first,
then the mean margin against the best competing miner. N_TRIAL rounds -> KEEP or ROLLBACK (undo.sh, armed the same way).
"""
import json
import subprocess
import time
from pathlib import Path

from .. import config as C
from . import capture as CP

LIVE = Path('/mnt/work/minos_subnet')
N_TRIAL = 6
N_BASE = 6


def bundles_dir():
    return C.ROOT / 'policy' / 'bundles'


def _git(*args):
    r = subprocess.run(['git', '-C', str(LIVE)] + list(args), capture_output=True, text=True)
    return r.returncode, r.stdout.strip()


def reads_all(commit, env):
    return all(_git('grep', '-q', '-F', k, commit, '--', 'scripts', 'utils')[0] == 0 for k in env)


LOAD_SH = r'''#!/bin/bash
# load.sh -- policy bundle @BID@ (policy loop cycle @CYCLE@, proposal @PID@), approved by @BY@: "@REF@".
# The change: @ENV_TEXT@
# Live tree @FROM@ -> @TO@ (ff-only when they differ). One restart with MINOS_ALLOW_RESUBMIT=0 right after the
# TARGET round's submission (and Miracle's post). Writes loaded.json beside this file. Undo: undo.sh (armed the same way).
set -u
TARGET=${TARGET_ROUND:?}; R=/mnt/work/minos_subnet; L=/root/.pm2/logs/minos-miner-out.log; ML=/root/.pm2/logs/miner-miracle02-out.log
FROM=@FROM@; TO=@TO@; B=@DIR@
PM2=/usr/bin/pm2; PM2DIR=$(dirname "$(readlink -f $PM2)")
say() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }
pm2s() { (cd / && env -i HOME=/root LANG=C.UTF-8 PATH=$PM2DIR:/usr/local/bin:/usr/bin:/bin timeout 60 $PM2 jlist 2>/dev/null) | python3 -c 'import json,sys
d=json.loads(sys.stdin.read()); a=[x for x in d if x.get("name")=="ap_thread"]
print(*((a[0]["pid"], a[0]["pm2_env"]["status"], a[0]["pm2_env"]["restart_time"]) if a else ("?","missing","?")))'; }
TGT_T=$(date -u -d "${TARGET/T/ }:00 UTC" +%s); NEXT=$((TGT_T + 72*60))
read -r OLD_PID OLD_ST OLD_RT < <(pm2s)
say "ARMED for the $TARGET round's submission; ap_thread $OLD_PID $OLD_ST restarts $OLD_RT; next round ~$(date -u -d @$NEXT +%H:%M:%SZ)"
while :; do
  [ "$(date -u +%s)" -gt $((NEXT + 120)) ] && { say "ABORT: no submission of $TARGET in time -- nothing changed"; exit 2; }
  last2=$(grep -a -E 'Submission ID:|Round ID:' $L | tail -2); prev=$(echo "$last2" | head -1); last=$(echo "$last2" | tail -1)
  if echo "$last" | grep -q 'Submission ID:' && echo "$prev" | grep -q "Round ID: $TARGET"; then break; fi
  if echo "$last" | grep -q 'Round ID:' && ! echo "$last" | grep -q "Round ID: $TARGET"; then say "ABORT: a later round started ($last) -- nothing changed"; exit 2; fi
  sleep 2
done
SUB_T=$(date -u -d "$(echo "$last" | cut -c1-25)" +%s); say "SUBMISSION seen: $(echo "$last" | sed 's/  */ /g')"
for i in $(seq 1 25); do
  mpost=$(grep -a -E '^[0-9T:-]+Z (submit OK|mirror: round end)' $ML | tail -1)
  mt=$(date -u -d "$(echo "$mpost" | cut -c1-20 | sed 's/T/ /; s/Z$/ UTC/')" +%s 2>/dev/null || echo 0)
  [ "$mt" -ge $((SUB_T - 120)) ] && { say "MIRACLE done: $(echo "$mpost" | cut -c1-80)"; break; }; sleep 2
done
lead=$((NEXT - $(date -u +%s))); [ $lead -ge 60 ] || { say "ABORT: only ${lead}s before the next round -- nothing changed"; exit 2; }
cd $R || exit 3
bad=0
[ "$(git rev-parse --short HEAD)" = "$FROM" ] || { say "GUARD: HEAD is not $FROM"; bad=1; }
[ -z "$(git status --porcelain)" ] || { say "GUARD: live tree not clean"; bad=1; }
[ "$(git rev-parse --abbrev-ref HEAD)" = "truth-indel-hom-floor" ] || { say "GUARD: branch is not truth-indel-hom-floor"; bad=1; }
grep -q '^MINOS_ALLOW_RESUBMIT=0$' .env || { say "GUARD: RESUBMIT is not 0"; bad=1; }
DR=$(ps -eo pid=,comm=,args= | awk '$2 ~ /^python/ && $0 ~ /deploy_recovery\.py/ && $0 !~ /--check/ {print $1}'); [ -n "$DR" ] && { say "GUARD: deploy_recovery.py running ($DR)"; bad=1; }
read -r pid st rt < <(pm2s); [ "$pid" = "$OLD_PID" ] && [ "$st" = online ] || { say "GUARD: ap_thread changed ($pid $st)"; bad=1; }
if [ "$TO" != "$FROM" ]; then git cat-file -e "$TO^{commit}" 2>/dev/null && git merge-base --is-ancestor $FROM $TO || { say "GUARD: $TO missing or not a descendant of $FROM"; bad=1; }; fi
[ $bad -eq 0 ] || { say "ABORT: a guard failed -- nothing changed"; exit 2; }
BK=/mnt/work/deploy_agent/env_backups/$(date -u +%Y%m%dT%H%M%SZ)_@BID@.env; cp -p .env $BK && say "env backup $BK"
if [ "$TO" != "$FROM" ]; then
  git merge --ff-only -q $TO || { say "ABORT: merge --ff-only failed"; exit 3; }
  [ "$(git rev-parse --short HEAD)" = "$TO" ] && [ -z "$(git status --porcelain)" ] || { git reset -q --keep $FROM; say "ABORT: tree not clean at $TO -- back at $FROM"; exit 3; }
  say "STEP tree $FROM -> $(git rev-parse --short HEAD)"
fi
python3 - "$B/bundle.json" .env <<'PYEOF' || { cp -p $BK .env; [ "$TO" != "$FROM" ] && git reset -q --keep $FROM; say "ABORT: .env not written -- restored"; exit 3; }
import json, sys
b = json.load(open(sys.argv[1])); p = sys.argv[2]
lines = open(p).read().split('\n')
for k, v in b['env'].items():
    hit = [i for i, l in enumerate(lines) if l.startswith(k + '=')]
    if hit:
        for i in hit:
            lines[i] = f'{k}={v}'
    else:
        if lines and lines[-1] == '':
            lines.pop()
        lines += [f'# policy bundle {b["bundle_id"]} (cycle {b["cycle"]}, approved by {b["approved_by"]})', f'{k}={v}', '']
open(p, 'w').write('\n'.join(lines))
PYEOF
say "STEP .env: @ENV_TEXT@"
lead=$((NEXT - $(date -u +%s))); last=$(grep -a -E 'Submission ID:|Round ID:' $L | tail -1)
if [ $lead -lt 45 ] || ! echo "$last" | grep -q 'Submission ID:'; then cp -p $BK .env; [ "$TO" != "$FROM" ] && git reset -q --keep $FROM; say "ABORT before restart (lead ${lead}s) -- tree and .env restored"; exit 3; fi
T_RS=$(date -u +%H:%M:%SZ)
(cd / && env -i HOME=/root LANG=C.UTF-8 PATH=$PM2DIR:/usr/local/bin:/usr/bin:/bin MINOS_ALLOW_RESUBMIT=0 timeout 120 $PM2 restart ap_thread >/dev/null 2>&1); say "RESTART issued at $T_RS rc=$?"
for i in $(seq 1 45); do read -r pid st rt < <(pm2s); [ "$pid" != "$OLD_PID" ] && [ "$st" = online ] && break; sleep 2; done
say "VERIFY pm2: ap_thread $OLD_PID -> $pid $st, restarts $OLD_RT -> $rt"
for i in $(seq 1 30); do MP=$(pgrep -P $pid -f 'neurons\.miner' | head -1); [ -n "$MP" ] && break; sleep 2; done
ENVSEEN=$(tr '\0' '\n' < /proc/$MP/environ 2>/dev/null | grep -E '^(MINOS_ALLOW_RESUBMIT|@KEYS_RE@)=' | tr '\n' ' ')
say "VERIFY miner pid $MP environ: $ENVSEEN"
ENVSEEN="$ENVSEEN" T_RS="$T_RS" TARGET="$TARGET" FROM="$FROM" TO_NOW="$(git rev-parse --short HEAD)" BK="$BK" B="$B" python3 - <<'PYEOF2'
import json, os, time
e = os.environ
json.dump({'ts': time.time(), 'restart': e['T_RS'], 'target_round': e['TARGET'], 'from': e['FROM'], 'to': e['TO_NOW'],
           'env_backup': e['BK'], 'environ': e['ENVSEEN']}, open(e['B'] + '/loaded.json', 'w'), indent=1)
PYEOF2
say "DONE: policy bundle @BID@ loaded (the loop observes the next @NTRIAL@ rounds)"
'''

UNDO_SH = r'''#!/bin/bash
# undo.sh -- roll back policy bundle @BID@: the .env backup load.sh made, the live tree back to @FROM@, one restart with
# MINOS_ALLOW_RESUBMIT=0 right after the TARGET round's submission. Run as: TARGET_ROUND=<round start> bash undo.sh
set -u
TARGET=${TARGET_ROUND:?}; R=/mnt/work/minos_subnet; L=/root/.pm2/logs/minos-miner-out.log; B=@DIR@; FROM=@FROM@
PM2=/usr/bin/pm2; PM2DIR=$(dirname "$(readlink -f $PM2)")
say() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }
[ -f $B/loaded.json ] || { say "ABORT: the bundle was never loaded"; exit 2; }
BK=$(python3 -c "import json; print(json.load(open('$B/loaded.json'))['env_backup'])")
TGT_T=$(date -u -d "${TARGET/T/ }:00 UTC" +%s); NEXT=$((TGT_T + 72*60))
while :; do
  [ "$(date -u +%s)" -gt $((NEXT + 120)) ] && { say "ABORT: no submission of $TARGET in time"; exit 2; }
  last2=$(grep -a -E 'Submission ID:|Round ID:' $L | tail -2); prev=$(echo "$last2" | head -1); last=$(echo "$last2" | tail -1)
  if echo "$last" | grep -q 'Submission ID:' && echo "$prev" | grep -q "Round ID: $TARGET"; then break; fi
  sleep 2
done
cd $R || exit 3
grep -q '^MINOS_ALLOW_RESUBMIT=0$' .env || { say "ABORT: RESUBMIT is not 0"; exit 2; }
cp -p .env $B/env_at_undo.env && cp -p $BK .env && say "STEP .env restored from $BK"
if [ "$(git rev-parse --short HEAD)" != "$FROM" ]; then git reset -q --keep $FROM && say "STEP tree back at $FROM"; fi
(cd / && env -i HOME=/root LANG=C.UTF-8 PATH=$PM2DIR:/usr/local/bin:/usr/bin:/bin MINOS_ALLOW_RESUBMIT=0 timeout 120 $PM2 restart ap_thread >/dev/null 2>&1); say "RESTART issued rc=$?"
python3 -c "import json,time; json.dump({'ts': time.time(), 'target_round': '$TARGET'}, open('$B/undone.json', 'w'))"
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
    if rc != 0:
        return {'wait': 'the live tree\'s HEAD is unreadable'}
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
    d = bundles_dir() / bid
    d.mkdir(parents=True, exist_ok=True)
    ap = s.get('approval') or {}
    bundle = {'bundle_id': bid, 'proposal_id': p['proposal_id'], 'cycle': s.get('cycle_id'), 'role': p.get('role'),
              'env': env, 'from_commit': live, 'to_commit': to, 'approved_by': ap.get('by'), 'approval_ref': ap.get('ref'),
              'approved_at': ap.get('at'), 'created': time.time(), 'state': 'STAGED', 'n_trial': N_TRIAL}
    CP.write_json_atomic(d / 'bundle.json', bundle)
    env_text = ' '.join(f'{k}={v}' for k, v in env.items())
    keys_re = '|'.join(env)
    common = dict(BID=bid, CYCLE=s.get('cycle_id'), PID=p['proposal_id'], BY=ap.get('by'),
                  REF=str(ap.get('ref') or '').replace('"', "'").replace('\n', ' ')[:200], ENV_TEXT=env_text,
                  FROM=live, TO=to, DIR=str(d), KEYS_RE=keys_re, NTRIAL=N_TRIAL)
    (d / 'load.sh').write_text(_fill(LOAD_SH, **common))
    (d / 'undo.sh').write_text(_fill(UNDO_SH, **common))
    for f in ('load.sh', 'undo.sh'):
        (d / f).chmod(0o755)
    return {'bundle_id': bid, 'dir': str(d), 'loader': str(d / 'load.sh'), 'undo': str(d / 'undo.sh'), 'armed': False,
            'from_commit': live, 'to_commit': to, 'env': env,
            'arm': f'TARGET_ROUND=<round start> bash {d / "load.sh"} (after that round\'s submission; an operator only)'}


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


def observe(s, n_trial=None, n_base=None):
    n_trial, n_base = int(n_trial or N_TRIAL), int(n_base or N_BASE)
    b = s['promotion']
    d = Path(b['dir'])
    lj = d / 'loaded.json'
    if not lj.exists():
        return {'final': False, 'why': f'waiting for an operator to arm {b["loader"]} after a submission'}
    t_load = float(json.loads(lj.read_text())['ts'])
    caps = []
    for p in CP.captures_dir().glob('round_*.json'):
        try:
            c = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if (c.get('published') or {}).get('state') == 'scored' and (c.get('published') or {}).get('margin') is not None:
            caps.append(c)
    caps.sort(key=lambda c: CP.t_of(c['round_id']))
    trial = [c for c in caps if CP.t_of(c['round_id']) >= t_load and _matches(c, b['env'])]
    base = [c for c in caps if CP.t_of(c['round_id']) < t_load][-n_base:]
    tr, bs = _summary(trial[:n_trial]), _summary(base)
    st_t, st_b = _stats(tr), _stats(bs)
    if len(trial) < n_trial:
        return {'final': False, 'why': f'{len(trial)} of {n_trial} trial rounds scored', 'trial': tr, 'baseline': bs,
                'trial_stats': st_t, 'baseline_stats': st_b}
    keep = (st_t['wins'] > st_b['wins']) or (st_t['wins'] == st_b['wins'] and st_t['mean_margin'] is not None
                                             and st_b['mean_margin'] is not None
                                             and st_t['mean_margin'] > st_b['mean_margin'])
    return {'final': True, 'verdict': 'KEEP' if keep else 'ROLLBACK', 'trial': tr, 'baseline': bs,
            'trial_stats': st_t, 'baseline_stats': st_b, 'undo': None if keep else b['undo'],
            'rule': 'outright wins first, then the mean margin against the best competing miner'}
