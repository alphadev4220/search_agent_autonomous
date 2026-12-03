#!/bin/bash
# run_suite.sh -- the miner repository's FULL test suite at one commit on server C, for the policy loop's builder
# (sa_auto/policy/build.py, Boris 2026-12-03 "I want the langgraph agent do everything without me"). The same isolation
# as the deploy agent's trial (deploy_recovery.py run_suite_remote): the commit cloned from a bundle, C's datasets bound
# inside it, the tree bound over /mnt/work/minos_subnet (C's own services use that path; nothing of theirs is written),
# an overlay on /mnt/work/minos (every write there discarded), a clean environment, nice 19 / ionice idle, a hard timeout.
# usage: run_suite.sh NAME SHA TIMEOUT_S     (suites/NAME/tree.bundle uploaded first; NAME starts with XPOLT_)
# Writes suites/NAME/{pid,pytest.log,junit.xml,rc}.
R=/mnt/work/minos_worktree/policy_replay
NAME=$1; SHA=$2; TMO=$3
case "$NAME" in XPOLT_*) ;; *) echo "refused: suite names start with XPOLT_"; exit 2;; esac
D=$R/suites/$NAME
[ -f $D/tree.bundle ] || { echo "refused: no $D/tree.bundle"; exit 2; }
[ -e $D/pid ] && kill -0 "$(cat $D/pid)" 2>/dev/null && { echo "already running: $NAME"; exit 3; }
cd $D || exit 1
rm -rf tree iso rc junit.xml pytest.log && mkdir -p iso
git init -q tree && git -C tree fetch -q ../tree.bundle "+refs/*:refs/*" && git -C tree checkout -q --detach "$SHA" || { echo "fetch of $SHA from the bundle failed"; exit 4; }
rm -rf tree/datasets tree/.venv && mkdir -p tree/datasets && ln -s /mnt/work/venv tree/.venv
BIND_SH='set -e; T=$1; O=$2; shift 2; if [ -d "$O/datasets" ]; then mount --bind "$O/datasets" "$T/datasets"; fi; mount --rbind "$T" "$O" || exit 97; cd "$O"; exec "$@"'
ISO_SH='set -e; U=$1; shift; i=0; while [ "$1" != -- ]; do p=$1; shift; mkdir -p "$U/$i/u" "$U/$i/w"; mount -t overlay overlay -o "lowerdir=$p,upperdir=$U/$i/u,workdir=$U/$i/w" "$p" || exit 97; i=$((i + 1)); done; shift; exec "$@"'
export TMO BIND_SH ISO_SH D
nohup bash -c '
  csub=$(mktemp -d)
  timeout -k 60 "$TMO" env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LANG=C.UTF-8 \
    PYTHONPATH=/mnt/work/recovery_agent/pytest_pkgs PYTHONDONTWRITEBYTECODE=1 MINOS_V2_C_SUBMIT_DIR="$csub" \
    MINOS_V2_C_SUBMIT_BAND=0 ionice -c3 nice -n 19 unshare --mount --propagation private -- \
    bash -c "$BIND_SH" _ "$D/tree" /mnt/work/minos_subnet \
    bash -c "$ISO_SH" _ "$D/iso" /mnt/work/minos -- \
    /mnt/work/venv/bin/python -m pytest -q -p no:cacheprovider --junitxml="$D/junit.xml" -o junit_family=xunit1 -- tests
  echo $? > "$D/rc"; rm -rf "$csub"' > $D/pytest.log 2>&1 < /dev/null &
echo $! > $D/pid
echo "started $NAME pid $(cat $D/pid)"
