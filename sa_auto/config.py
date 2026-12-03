"""Paths, switches and the budget profile of the autonomous improvement loop.

INACTIVE BY DEFAULT. The controller runs real execution (C launches, live proposals, activations) only when ALL hold:
  * the file <root>/ACTIVE exists (created by a human, never by this code), and
  * config/budget_profile.json exists and passes validation (aggregate limits), and
  * the adapter in question is enabled in that profile.
Without them every path still works against the replay / fake adapters (tests, the vertical-slice demonstration,
dry runs), and real adapters refuse with a clear reason.

Everything is overridable through SA_AUTO_HOME (a test or rehearsal root) so tests never touch the real state.
"""
import json
import os
from pathlib import Path

ROOT = Path(os.environ.get('SA_AUTO_HOME') or '/mnt/work/search_agent_autonomous')
STATE = ROOT / 'state'
DB_PATH = STATE / 'auto.db'
EXPERIMENTS = ROOT / 'experiments'
REPORTS = ROOT / 'reports'
BUNDLES = ROOT / 'bundles'
APPROVALS = ROOT / 'approvals'
HANDOFFS = ROOT / 'handoffs'
CONFIG = ROOT / 'config'
BUDGET_PROFILE = CONFIG / 'budget_profile.json'
ACTIVE_FLAG = ROOT / 'ACTIVE'

#: the running agent and the miner -- READ ONLY from here
SA_HOME = Path(os.environ.get('SA_AUTO_SA_HOME') or '/mnt/work/search_agent')
MINOS = Path(os.environ.get('SA_AUTO_MINOS') or '/mnt/work/minos_subnet')
SCORER_PATH = Path(os.environ.get('SA_AUTO_SCORER') or (MINOS / 'utils' / 'scoring_v2.py'))
SA_CTEST = SA_HOME / 'tools' / 'sa_ctest.py'
SA_PROPOSE = SA_HOME / 'tools' / 'sa_propose.py'
SA_STATE_TOOL = SA_HOME / 'tools' / 'sa_state.py'
CTESTS = SA_HOME / 'ctests'

#: lease length for a claimed experiment step; a controller that dies holds nothing longer than this
LEASE_S = 300
#: launch attempts before an experiment fails (each after reconciling the stable remote id)
MAX_LAUNCH_ATTEMPTS = 3
#: fetch / validation attempts before an experiment fails
MAX_FETCH_ATTEMPTS = 4
RETRY_BACKOFF_S = (30, 120, 600)

#: the aggregate limits a budget profile must state (None anywhere = profile invalid -> expensive execution disabled)
REQUIRED_LIMITS = ('c_max_concurrent_experiments', 'c_max_cpu_threads', 'c_max_ram_gb', 'c_max_hours_per_experiment',
                   'c_max_hours_per_day', 'c_max_evals_per_experiment', 'c_max_disk_gb', 'c_max_transfer_gb_per_day',
                   'model_sessions_per_day', 'live_max_configs_per_round')


#: THE MODEL POLICY (Boris 2026-11-16): search (planning), experiment interpretation (follow-up planning from the
#: parent's evidence) and independent review run as SEPARATE short sessions on claude-opus-5-5 at high effort.
#: Scheduling, validation, scoring and budgets are code; no model is called per GATK evaluation. A session that ran on
#: any other model is a FALLBACK: recorded, and never treated as the same experimental condition.
MODEL_POLICY = {
    'reason': {'model': 'claude-opus-5-5', 'effort': 'high', 'uses': 'search: families, mechanisms, predictions, plans'},
    'interpret': {'model': 'claude-opus-5-5', 'effort': 'high',
                  'uses': 'experiment interpretation: the follow-up plan from the parent evidence'},
    'review': {'model': 'claude-opus-5-5', 'effort': 'high',
               'uses': 'independent review of the frozen protocol and the raw evidence'},
    # THE POLICY LOOP (Boris 2026-12-02 "Use the configured Claude model for diagnosis, proposals, and independent
    # review"): sa_auto/policy -- three more separate sessions, same model and effort
    'diagnose': {'model': 'claude-opus-5-5', 'effort': 'high',
                 'uses': 'policy loop: one missed opportunity in a captured round, observed vs untested'},
    'propose': {'model': 'claude-opus-5-5', 'effort': 'high',
                'uses': 'policy loop: one versioned policy change, its mechanism, budget and rejection result'},
    'policy_review': {'model': 'claude-opus-5-5', 'effort': 'high',
                      'uses': 'policy loop: independent review of a proposal and its C evidence'},
    # THE POLICY LOOP'S BUILDER (Boris 2026-12-03 "I want the langgraph agent do everything without me"): a code proposal
    # implemented in a scratch worktree (edit tools only), tested on C by code before anything runs it
    # THE TRIAL PROTOCOL (Boris 2026-12-03): the proposer restates its trial's rounds and rejection conditions in the
    # evaluator's vocabulary before the review
    'protocol': {'model': 'claude-opus-5-5', 'effort': 'high',
                 'uses': 'policy loop: the proposer restates its trial protocol in the machine-readable vocabulary'},
    'build': {'model': 'claude-opus-5-5', 'effort': 'high',
              'uses': 'policy loop: implement one code proposal behind default-off switches in a scratch worktree'},
}
#: sessions per experiment per kind: a model is consulted per experiment step, never per configuration
MAX_SESSIONS_PER_EXPERIMENT_KIND = 1


def model_policy(kind):
    p = MODEL_POLICY.get(kind)
    if p is None:
        raise KeyError(f'no model policy for session kind {kind}')
    return dict(p)


def is_active():
    return ACTIVE_FLAG.exists()


def load_budget_profile():
    """(profile dict or None, list of problems). A missing or incomplete profile disables unattended expensive work."""
    if not BUDGET_PROFILE.exists():
        return None, [f'no budget profile at {BUDGET_PROFILE}: aggregate limits {", ".join(REQUIRED_LIMITS)} are unset']
    try:
        p = json.loads(BUDGET_PROFILE.read_text())
    except Exception as e:                                          # noqa: BLE001
        return None, [f'budget profile unreadable: {type(e).__name__}: {e}']
    lim = p.get('limits') or {}
    missing = [k for k in REQUIRED_LIMITS if lim.get(k) is None]
    probs = [f'budget profile lacks {k}' for k in missing]
    if not p.get('approved_by') or not p.get('approval_ref'):
        probs.append('budget profile has no approved_by / approval_ref (a human approval record)')
    return (p if not probs else None), probs


def ensure_dirs():
    for d in (STATE, EXPERIMENTS, REPORTS, BUNDLES, APPROVALS, HANDOFFS, CONFIG):
        d.mkdir(parents=True, exist_ok=True)

#: a run drained for priority work is requeued (same frozen plan, a fresh remote name) at most this many times
MAX_DRAINS = 3
#: consecutive monitoring ticks that must see priority work before our run is drained (one busy sample is noise)
YIELD_STRIKES = 2
