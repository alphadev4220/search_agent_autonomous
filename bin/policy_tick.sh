#!/bin/bash
# policy_tick.sh -- one tick of the policy loop (sa_auto/policy; Boris 2026-12-02 "finish the agent asap"), under a lock.
# The transient systemd timer sa-policy-tick.timer runs it every 5 minutes; stop it with
#   systemctl stop sa-policy-tick.timer
# A tick captures newly revealed rounds, advances every cycle one step (model sessions under the sa_auto budget, C runs
# one at a time while C is free) and starts the next cycle when none is before its approval. It never answers an
# approval, never arms a loader and never touches the miner.
cd /mnt/work/search_agent_autonomous || exit 1
exec 9>/tmp/sa_policy_tick.lock
flock -n 9 || exit 0
{ echo "=== $(date -u +%FT%TZ) tick"; timeout 900 nice -n 10 /mnt/work/venv_graph/bin/python -m sa_auto.policy.cli tick; echo "rc=$?"; } >> policy/watch.log 2>&1
