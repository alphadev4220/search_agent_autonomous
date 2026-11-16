# Final report -- sa_auto (2026-11-16)

**Bottom line:** the isolated prototype is built and its operational behaviour is verified: 68 tests and a vertical-slice
demonstration, all on server C. It is INACTIVE. It has **not** shown any score gain. That needs confirmation-mode runs
on C, which wait on an approved budget profile. Nothing in the running agent, the miner, the fleet, the scorer or
recovery was changed.

## Implemented and verified (tests on C: `68 passed`; bridge: `48 passed`)

| spec | what | verified by |
|---|---|---|
| 2 | one durable controller; code owns state, reservations, validation, evidence, retries, authorization; sessions are short, evidence-triggered handoffs; agents cannot rewrite evidence, override budgets or approve their own changes | `test_reviewer_cannot_be_author`, `test_evidence_and_plan_immutable`, `test_discovery_never_accept_and_reviewer_only_lowers`, the extension tests |
| 3 | persisted lifecycle QUESTION ... decision + PAUSED / RETRY_WAIT / FAILED / CANCELLED; the full experiment record; stable remote id before launch; reconcile before retry; leases; idempotent transitions, events, artifacts, ledger; completion goes straight into fetch and validation | `test_restart_at_every_transition` (8 crash points), `test_lost_ack_reconciled_not_relaunched`, `test_duplicate_launch_two_controllers`, `test_duplicate_completion_events`, `test_launch_never_happens_fails_after_bounded_attempts` |
| 5 | role evidence kept apart (opening/restart finish, refinement gains and cost, predictor calibration); `validated_gain` only from an ACCEPTed CONFIRMATION; allocation by role, not by one label; the operational "proven" untouched | `test_roles_kept_apart_and_allocation`, `test_validated_gain_only_from_accepted_confirmation` |
| 4 | family memory and explicit next actions; a weak family gets its minimum opportunity; stops for repeats, failures, deadline (measured latency), budget, exhausted hypothesis | `test_weak_first_batch_...`, `test_hard_stops[4]`, `test_confirm_compensate_expand` |
| 6 | components and deltas from the LOADED scorer (`utils/scoring_v2.py`, sha 73d7581050ebd259), the nonlinear germline term included: the parts sum to the score exactly | `test_components_are_the_scorers_own` |
| 6 | availability classes with timestamps; a live / confirmation view cannot read post-reveal data; retrieval of wins AND losses, only rounds revealed before the decision, missing features listed | `test_view_blocks_post_reveal`, `test_retrieval_wins_and_losses_and_time` |
| 7 | complete ingestion: entirely failed proposals kept; failed time counted; parent kind recorded; versions from the proposal log; the audit of the running agent | `test_audit_and_ingest_keep_entirely_failed_proposals`, `test_entirely_failed_batch_is_recorded` |
| 8 | confirmation decisions independent of published values | `test_confirmation_decisions_ignore_published_values` (arbitrary published values leave every decision unchanged) |
| 8 | live variant of a C data directory (recovered key, live T, our live row only), leakage check | `test_live_variant_has_no_post_reveal` |
| 9 | atomic reservations; one C experiment at a time; daily budget; ceilings; monitoring during a run; yield and drain; occupancy by the agent's own C tests; refusal without ACTIVE + profile | `test_single_c_slot_second_waits`, `test_budget_exhaustion_waits`, `test_monitoring_stops_over_reservation`, `test_resource_pressure_no_dispatch_and_drain`, `test_external_occupancy_waits`, `test_expensive_pool_refused_...`, `test_cancel_releases` |
| 10 | content-addressed immutable bundles; review + authorization required; standing authorizations by kind; queue during controlled comparisons (or CONFOUNDED); rollback restores the pin | `test_bundle_immutable_and_versioned`, `test_authorization_required_and_queue_and_rollback`, `test_unreviewed_bundle_cannot_be_authorized` |
| model policy | sessions on claude-opus-5-5 / effort high, separate for search, interpretation and review; requested and actual model recorded from the session log; a fallback (other model, code reviewer, unrecorded) is a different condition: never ACCEPT, no `validated_gain`; the model budget is enforced with no substitute; one session per experiment step, never per evaluation; the reviewer gets the frozen protocol and the raw artifacts | `tests/test_model_policy.py` (10 tests) |
| 4 / 7 | stale epochs rejected at submission and at ingestion; dry-run only | `test_live_stale_epoch_and_dry_run` |
| 3 / 7 | invalid evidence: missing artifacts (bounded retry), INSTRUMENT FAIL, any row score not reproduced by the scorer | `test_missing_artifacts_*`, `test_invalid_evidence_fails[2]`, `test_archived_experiment_reproduces_through_the_scorer` |

**The vertical slice on an archived experiment** (`demo/vertical_slice.py`, `docs/DEMO_TRANSCRIPT.txt`,
`docs/EXAMPLE_RECORD.json`). The agent's C test `sa_hetcut_e7a9` was replayed:
- **Interruptions:** the controller was killed and restarted at 7 transition points in sequence, with a lost launch
  acknowledgement and a duplicate completion event. The 8th point is covered by the tests.
- **Idempotency:** one launch, artifacts recorded once, no duplicate ledger rows, the reservation released.
- **Evidence:** all 12,230 non-gated scored rows (of 12,633) were re-derived exactly by the loaded scorer at T=383.
- **Decision:** **REJECT**, persisted with its reason. The best search config, 82.698, was 0.086 *below* our own
  submission's 82.784.

**Read-only audit of the running agent** (round `0e3854dbc40a9488`):
- 4,142 engine-seconds of failed configs (18% of its engine time) missing from its accounting;
- no rule version on any of 1,798 rows;
- 1,570 "parents" that are only the champion at draw time;
- 980 rows without a search epoch;
- 6 seed files consumed without identity;
- 8 rules whose batch size changed without a new version.

**Production bridge (prepared, tested, not merged, not loaded):** `docs/bridge_agent_provenance.patch`, branch
`feat/sa-auto-bridge` `cbef7fb`. The provenance is opt-in; on C the 43 existing agent tests pass unchanged plus 5 new
ones.

## Implemented, NOT verified against the real systems
- **The C adapter** (`adapters/ctest.py`, wrapping `sa_ctest.py`) has never launched anything: the governor refuses the
  C pool while inactive. Its reconcile-by-name logic is tested only through the fake adapter with the same contract.
- **Confirmation on C:** the live-variant data directory is built and leak-checked locally. No harness run on it has
  been done, and that run is the first expensive step.
- **The claude session backend** for the reasoner and reviewer: the command line, the requested-vs-actual records, the
  fallback rule and the budget are tested with a stand-in process that writes a real-format stream log. No real Opus
  session has been started: that needs ACTIVE and a budget profile. The agent definitions are in `docs/agents/`, not
  installed. The demo's review is the deterministic code reviewer, now recorded as a FALLBACK (its REJECT stands, since a
  fallback can lower a decision but never raise one).
- **The live loop** (`live.py`): it produces dry-run `sa_propose.py --dry` commands only. Real submission raises
  NotImplementedError until the bridge and `sa_propose.py`'s side exist.

## Inactive / missing
- **Activation switches:** `ACTIVE` does not exist, and `config/budget_profile.json` does not exist. It needs 9
  aggregate limits plus an approval record; the template is `config/budget_profile.example.json`. Unattended expensive
  execution stays disabled.
- **Bridge:** not merged. `sa_propose.py` doesn't yet write `rule_version` / `exp` / `epoch`.

## Performance
**No score improvement has been shown.** The performance acceptance criterion (better final published outcomes under
the declared comparison) can only be met by confirmation experiments on unseen rounds at equal budget. The one result
this system has evaluated is the archived agent test, and it was a rejection.
