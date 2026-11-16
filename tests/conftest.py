import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
SCORER = Path(os.environ.get('SA_AUTO_TEST_SCORER') or (HERE / 'fixtures' / 'scoring_v2.py'))
ARCHIVE = HERE / 'fixtures' / 'archive' / 'sa_hetcut_e7a9'
ARCHIVE_T = 383.0                    # the archived round's t_true (ctests/data/sa_e7a95976/round.json)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Every path of the system inside tmp_path; the real scorer file; nothing ACTIVE."""
    from sa_auto import config as C
    for name, sub in (('ROOT', ''), ('STATE', 'state'), ('EXPERIMENTS', 'experiments'), ('REPORTS', 'reports'),
                      ('BUNDLES', 'bundles'), ('APPROVALS', 'approvals'), ('HANDOFFS', 'handoffs'),
                      ('CONFIG', 'config')):
        monkeypatch.setattr(C, name, tmp_path / sub if sub else tmp_path)
    monkeypatch.setattr(C, 'DB_PATH', tmp_path / 'state' / 'auto.db')
    monkeypatch.setattr(C, 'BUDGET_PROFILE', tmp_path / 'config' / 'budget_profile.json')
    monkeypatch.setattr(C, 'ACTIVE_FLAG', tmp_path / 'ACTIVE')
    monkeypatch.setattr(C, 'SCORER_PATH', SCORER)
    monkeypatch.setattr(C, 'RETRY_BACKOFF_S', (0, 0, 0))
    C.ensure_dirs()
    return tmp_path


@pytest.fixture
def store(home):
    from sa_auto.store import Store
    return Store(home / 'state' / 'auto.db')


@pytest.fixture
def gov(store):
    from sa_auto.governor import Governor
    return Governor(store, profile=None, problems=['no budget profile (test)'])


def fake_plan(**kw):
    p = {'round_key': 'round_' + '0' * 16, 'adapter': 'fake', 'mode': 'DISCOVERY', 'role': 'refinement',
         'resources': {'hours': 0.5, 'evals': 1000, 'cpu_threads': 8, 'ram_gb': 16},
         'criteria': {'metric': 'best_minus_baseline', 'accept_at_least': 0.02, 'reject_below': 0.0, 'min_scored': 5},
         'reject_conditions': ['best_minus_baseline < 0', 'instrument fails', '>40% configs fail'],
         'expected': {'best_minus_baseline': [0.0, 0.1]}, 'targets': 400.0, 'author': 'reasoner-session-1',
         'follow_ups_left': 1}
    p.update(kw)
    return p
