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
`../.venv/bin/python -m pytest -q tests` there (58 tests). The vertical slice: `demo/vertical_slice.py` (see
`docs/DEMO_TRANSCRIPT.txt`, `docs/EXAMPLE_RECORD.json`).

## Modes, never mixed

* **DISCOVERY**: published truth may guide the search (the existing C harness). Establishes what may exist. Never deployable.
* **CONFIRMATION**: the method is frozen first; candidates, adaptation and the final choice read live information only;
  published truth assesses the choice afterwards, on rounds the discovery did not see, at the same budget as the baseline.
* **REPLAY**: an archived run served again, with its own identities.
