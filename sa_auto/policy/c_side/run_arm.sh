#!/bin/bash
# run_arm.sh -- one policy-replay arm on server C (the policy loop's "Run on C", Boris 2026-12-02), in a private mount
# namespace: the replay tree bound over /mnt/work/minos_subnet (C's own services use that path; nothing of theirs is
# written), C's datasets under it with A's reference copy of the chromosome over it, an overlay on /mnt/work/minos (every
# write there discarded), a clean environment, nice 19 / ionice idle, a hard timeout.
# usage: run_arm.sh NAME TREE CHROM TIMEOUT_S -- python args...      (NAME = the arm's stable remote name, XPOL_...)
# Writes runs/NAME/{pid,out.txt,rc}; the arm itself writes runs/NAME/status.json and result.json.
R=/mnt/work/minos_worktree/policy_replay
NAME=$1; TREE=$2; CHROM=$3; TMO=$4; shift 4; [ "$1" = -- ] && shift
case "$NAME" in XPOL_*) ;; *) echo "refused: arm names start with XPOL_"; exit 2;; esac
[ -d "$TREE/scripts/solver_v2" ] || { echo "refused: no replay tree at $TREE"; exit 2; }
RA=/mnt/work/minos_worktree/inv_c/datasets_A
[ -d "$RA/reference/$CHROM" ] || { echo "refused: no A reference for $CHROM in $RA"; exit 2; }
OUT=$R/runs/$NAME; mkdir -p $OUT/iso || exit 1
[ -e $OUT/pid ] && kill -0 "$(cat $OUT/pid)" 2>/dev/null && { echo "already running: $NAME"; exit 3; }
BIND_SH='set -e; T=$1; O=$2; RA=$3; CH=$4; shift 4; mkdir -p "$T/datasets"; mount --bind "$O/datasets" "$T/datasets"; mount --bind "$RA/reference/$CH" "$T/datasets/reference/$CH"; mount --rbind "$T" "$O" || exit 97; cd "$O"; exec "$@"'
ISO_SH='set -e; U=$1; shift; i=0; while [ "$1" != -- ]; do p=$1; shift; mkdir -p "$U/$i/u" "$U/$i/w"; mount -t overlay overlay -o "lowerdir=$p,upperdir=$U/$i/u,workdir=$U/$i/w" "$p" || exit 97; i=$((i + 1)); done; shift; exec "$@"'
rm -f $OUT/rc
export TMO BIND_SH ISO_SH TREE RA CHROM OUT R
nohup bash -c '
  timeout -k 60 "$TMO" env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LANG=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 ionice -c3 nice -n 19 unshare --mount --propagation private -- \
    bash -c "$BIND_SH" _ "$TREE" /mnt/work/minos_subnet "$RA" "$CHROM" \
    bash -c "$ISO_SH" _ "$OUT/iso" /mnt/work/minos -- /mnt/work/venv/bin/python -B "$R/h/replay_arm.py" "$@"
  echo $? > "$OUT/rc"' _ "$@" > $OUT/out.txt 2>&1 < /dev/null &
echo $! > $OUT/pid
echo "started $NAME pid $(cat $OUT/pid)"
