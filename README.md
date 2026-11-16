# sa_auto: the autonomous improvement loop around the Minos search agent

**Status: an isolated, verified prototype. It is INACTIVE.** It changes nothing in the running agent
(`/mnt/work/search_agent/`), the miner, the fleet, the scorer or recovery. Expensive execution (C, live) is refused until a human
creates `ACTIVE` and an approved `config/budget_profile.json` (see `docs/ACTIVATION.md`).

The objective is the best PUBLISHED score reached under comparable resources. Proposal counts, prediction accuracy and
champion steps are diagnostics only.

## Architecture

```
            evidence-triggered short sessions                code owns state, budgets, evidence, decisions
  +---------------------------+   packets / answers   +--------------------------------------------------+
  | reasoner (plans, families,|<--------------------->|  controller (durable, leased, idempotent steps)   |
  |  mechanisms, predictions) |                       |   QUESTION > PLANNED > WAIT_RESOURCE > RESERVED  |
  | reviewer (attribution,    |<--------------------->|   > RUNNING > VALIDATING > REVIEWING > decision  |
  |  leakage, fairness)       |                       |   + PAUSED / RETRY_WAIT / FAILED / CANCELLED     |
  +---------------------------+                       +----+---------------+---------------+-------------+
                                                           |               |               |
                                     governor (reservations, budget, yield)  evidence (loaded scorer)  bundles
                                                           |
                                adapters: ctest (sa_ctest.py, C)  replay (archived run)  fake (tests)  live (inactive)
```

| module | what it does |
|---|---|
| `store.py` | SQLite (WAL): experiments, transitions, events, leases, reservations, ledger, artifacts, families, role evidence, observations, bundles, authorizations. Every write is a transaction; transitions, events, artifacts and ledger rows carry unique keys. |
| `lifecycle.py` | the experiment and bundle state machines |
| `controller.py` | one durable step per state per tick under an expiring lease; stable remote id persisted before launch; reconcile before retry; completion detected by its own RUNNING step and fetched + validated in the same tick; deterministic follow-up ids |
| `governor.py` | atomic reservations; one C experiment at a time; daily budget; per-job ceilings as ceilings; monitoring while running; yield to priority work; extensions need a reason and someone else's authorization |
| `evidence.py` | validation: all artifacts, INSTRUMENT OK, EVERY row's score recomputed by the loaded scorer, summary consistency, failed configs and their time counted; mode label (DISCOVERY / REPLAY never deployable) |
| `scoring.py` | components (core, germline, per-class F1, points held and lost) through the loaded `utils/scoring_v2.py`; scorer identity = its sha256 |
| `review.py` | reasoner / reviewer handoffs (file, rules, claude backends); predeclared criteria; the reviewer can only lower a decision |
| `families.py` | family memory and the explicit next action (REFINE / JOINT_COMPENSATE / EXPAND_BOUNDARY / CONFIRM / STOP), minimum opportunity before a weak family stops |
| `roles.py` | opening/restart, refinement and predictor evidence kept apart; `validated_gain` only from an ACCEPTed CONFIRMATION; allocation by role with an exploration floor |
| `knowledge.py` | observations with availability (PRE_SEARCH / DURING_SEARCH / POST_REVEAL) and time; a live or confirmation View cannot read post-reveal data; retrieval of wins AND losses with missing features listed |
| `confirm.py` | confirmation protocol: frozen method, live-only decisions, published assessment afterwards; the live variant of a C data directory (recovered key, live T, our live row only) |
| `audit.py` | read-only audit of the running agent's records; complete ingestion (failed proposals, failed time, parent kind, versions) |
| `bundles.py` | content-addressed immutable bundles; STAGED > AUTHORIZED > ACTIVE > OBSERVED > KEEP / ROLLBACK; pinning; queue during controlled comparisons |
| `live.py` | the live loop (inactive): context snapshot, portfolio, epoch-checked dry-run submission through `sa_propose.py` |
| `dashboard.py`, `cli.py` | the report; operator commands |

## Operating guide

```
cd /mnt/work/search_agent_autonomous
python -m sa_auto.cli report                 # what runs, latest result, knowledge, next, budget, activation waits
python -m sa_auto.cli show <EXP>             # one record with its transition history and artifacts
python -m sa_auto.cli pause|resume|cancel <EXP> --why "..."
python -m sa_auto.cli audit <round_key>      # read-only audit of the running agent's records for one round
python -m sa_auto.cli authorize --scope activate_bundle --subject <bundle> --by <human> --ref "<quote>"
```
Tests run on server C only: `rsync` this tree to `/mnt/work/sa_auto_test/src/` and run
`../.venv/bin/python -m pytest -q tests` there (68 tests). The vertical slice: `demo/vertical_slice.py` (see
`docs/DEMO_TRANSCRIPT.txt`, `docs/EXAMPLE_RECORD.json`).

## Model policy

- **Separate sessions:** search (`reason`), experiment interpretation (`interpret`, the follow-up plan from a parent's
  evidence) and independent review (`review`) each run as their own short session on **claude-opus-5-5** at
  **effort high** (`config.MODEL_POLICY`; `--model claude-opus-5-5 --effort high --session-id <uuid>`).
- **One session per experiment step:** at most one session per experiment and kind, started at QUESTION or REVIEWING.
  Scheduling, validation, scoring and budgets are code; no model is called per GATK evaluation (tested with 5 and 600
  evaluations: one review session either way).
- **What the reviewer reads:** the frozen protocol (plan + hash, criteria, rejection conditions, expectations, limits)
  and the raw evidence (every artifact's path and sha256), in a session other than the planning one.
- **Requested vs actual model:** every session record holds the requested model and effort and the models that
  actually answered, read from the session's own stream log (init + assistant messages + the result's `modelUsage`),
  plus cost and tokens.
- **Fallbacks:** any other model, the deterministic code reviewer, or an unrecorded file answer is a FALLBACK. It is
  stored in `model_condition`, shown on the dashboard, caps a decision at CONFIRM (never ACCEPT), and blocks
  `validated_gain`.
- **Budget:** the approved model budget (`model_sessions_per_day`, optional `model_cost_usd_per_day`) is checked
  before every session. A refused session leaves the step waiting with the reason; nothing is substituted.

## Modes, never mixed

* **DISCOVERY**: published truth may guide the search (the existing C harness). Establishes what may exist. Never deployable.
* **CONFIRMATION**: the method is frozen first; candidates, adaptation and the final choice read live information only;
  published truth assesses the choice afterwards, on rounds the discovery did not see, at the same budget as the baseline.
* **REPLAY**: an archived run served again, with its own identities.
