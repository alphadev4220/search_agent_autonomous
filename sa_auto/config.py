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
