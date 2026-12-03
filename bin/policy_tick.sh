#!/bin/bash
# policy_tick.sh -- one tick of the policy loop (sa_auto/policy), under a lock.
# The transient systemd timer sa-policy-tick.timer runs it every 5 minutes; stop it with
#   systemctl stop sa-policy-tick.timer
# A tick captures newly revealed rounds, advances every cycle one step (model sessions under the sa_auto budget, C runs
# one at a time while C is free) and starts the next cycle when none is before its approval. With the AUTONOMY on
# (policy/autonomy.json, Boris 2026-12-03 "I want the langgraph agent do everything without me") it also approves an
# ADVANCE review, arms the bundle's loader / undo for the round in progress and builds code proposals; policy/STOP
# stops every autonomous act (cli stop --why ...).
# The sessions, loaders and undos a tick starts run detached and must outlive it: under systemd the service needs
# KillMode=process, or systemd kills them with the tick -- the tick refuses to run otherwise.
cd /mnt/work/search_agent_autonomous || exit 1
export HOME=/root LANG=C.UTF-8
exec 9>/tmp/sa_policy_tick.lock
flock -n 9 || exit 0
if [ -n "${INVOCATION_ID:-}" ]; then
  km=$(systemctl show -p KillMode --value sa-policy-tick.service 2>/dev/null)
  if [ "$km" != process ]; then
    echo "=== $(date -u +%FT%TZ) REFUSED: sa-policy-tick.service has KillMode=${km:-?}; it needs KillMode=process (the sessions and loaders a tick starts would die with it)" >> policy/watch.log
    exit 0
  fi
fi
{ echo "=== $(date -u +%FT%TZ) tick"; timeout 900 nice -n 10 /mnt/work/venv_graph/bin/python -m sa_auto.policy.cli tick; echo "rc=$?"; } >> policy/watch.log 2>&1
