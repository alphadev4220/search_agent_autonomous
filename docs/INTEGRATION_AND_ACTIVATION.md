# Production integration, activation and rollback

Nothing below is active. Each step needs its own explicit approval.

## 1. The production bridge (prepared, tested, NOT merged, NOT loaded)

**Why:** the running agent's result rows cannot tell an experiment's results apart reliably. The read-only audit of
round `0e3854dbc40a9488` (11-16 00:13Z) found:
- 1,798 agent rows with no rule version;
- 980 rows without a search epoch;
- 1,570 rows whose `parent_hash` is the champion at draw time, even for whole configs the agent wrote;
- 4,142 engine-seconds of failed configs (18% of the agent's engine time) missing from its study accounting;
- 6 seed files consumed with no recorded identity;
- 8 rules whose batch size `n` changed without a new version.

**The patch:** `docs/bridge_agent_provenance.patch`, branch `feat/sa-auto-bridge` (commit `cbef7fb`, on top of live
`e0c30aa`), worktree `/mnt/work/minos_worktree/sa-auto-bridge`. It touches `scripts/solver_v2/supply/agent.py` only.
- **Opt-in provenance:** a proposal that declares `rule_version`, `exp` or `epoch` gets
  `agent_rule_version` / `agent_exp` / `agent_epoch` and `agent_parent_kind` on every config it makes. Parent kind is
  `none` for a whole config, and `draw_champion` for a recipe or a partial config.
- **Stale proposals:** a proposal for another search epoch is refused as `stale`.
- **Seed identity:** the seeds event logs `file_sha256`, and declared provenance rides on the seed candidates.
- **Compatibility:** a proposal that declares none of the new fields is taken exactly as before.

**Tested on C** (`iso_cmd.sh`, isolated): 48 passed. That is the 43 existing `test_supply_agent.py` tests, unchanged,
plus 5 new ones in `tests/test_sa_auto_bridge.py`.

**To load it** (on Boris's word only): merge `feat/sa-auto-bridge` into the live branch and restart `ap_thread` right
after a round's submission, with `MINOS_ALLOW_RESUBMIT=0`, using the usual loader pattern.
- **Rollback:** reset to `e0c30aa` and restart after a submission.
- **Inert until used:** the patch changes nothing until a proposal declares the fields.

**The second half, on the agent's side** (not written): `sa_propose.py` would add `rule_version` (from the rule),
`exp` and `epoch` (the round's current search) to the proposal JSON it writes. That is a change to the agent's own tool.

## 2. Turning the system on (none of this is done)

1. **Budget profile.** A human fills `config/budget_profile.json` from `config/budget_profile.example.json`, with every
   limit set plus `approved_by` and `approval_ref`. These are missing today:
   - `c_max_cpu_threads`, `c_max_ram_gb`, `c_max_hours_per_experiment`, `c_max_hours_per_day`;
   - `c_max_evals_per_experiment`, `c_max_disk_gb`, `c_max_transfer_gb_per_day`;
   - `model_sessions_per_day`, `live_max_configs_per_round`.

   Set `enabled_pools.C` to true to allow C experiments.
2. **`touch /mnt/work/search_agent_autonomous/ACTIVE`** (a human).
3. **A scheduler** runs `python -m sa_auto.cli tick` every minute, for example as a pm2 process
   `sa-auto-controller` running a loop of `tick; sleep 60`. It's safe to run twice: leases and idempotent steps.
4. **Session backend.** The `rules` backend is the deterministic reviewer. The `claude` backend uses
   `docs/agents/*.md` installed as `~/.claude/agents/sa-auto-reviewer.md` / `sa-auto-reasoner.md`.

**Off:** `rm ACTIVE`. Running C work drains through the governor, reservations are released by the controller, and
nothing new is dispatched. `python -m sa_auto.cli cancel <EXP>` ends one experiment, including its own C run, and no
other process.

## 3. Generator bundles (activation and rollback)

- **Create:** `bundles.create(...)` builds a content-addressed bundle with its supporting experiments and review. It
  can't be authorized without a reviewer ACCEPT and an authorization record
  (`cli authorize --scope activate_bundle --subject <id> --by <human> --ref "<quote>"`). A standing authorization
  covers a bundle kind only if a human recorded one.
- **Activate:** `bundles.activate(store, id, boundary)` pins `state/active_bundle.json`.
  - It is queued while a controlled comparison is pinned to the current bundle; forcing it marks those comparisons
    CONFOUNDED.
  - For an opening generator, the live effect is the command printed by `bundles.activation_instruction(id)`, e.g.
    `sa_open.py set --cmd <bundle>/generator.py`. It takes effect at the next round start.
- **Rollback:** `bundles.rollback(store, id, why)` restores the previous pin. Run the previous `sa_open.py set --cmd`
  printed for it.
