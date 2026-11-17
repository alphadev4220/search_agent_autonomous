"""The agent's C requests: a standing authorization, code validation, DISCOVERY plans, the cap evidence."""
import json

import pytest

from conftest import fake_plan
from sa_auto import config as C
from sa_auto import evidence, intake
from sa_auto.adapters.confirm_c import DiscoveryCAdapter
from sa_auto.adapters.fake import synth_rows
from sa_auto.controller import Controller
from sa_auto.governor import Governor

PROFILE = {'limits': {'c_max_hours_per_experiment': 1.5, 'c_max_cpu_threads': 24, 'c_max_evals_per_experiment': 20000,
                      'c_max_ram_gb': 48}}


@pytest.fixture(autouse=True)
def _cap_tests_on(monkeypatch):
    monkeypatch.setattr(intake, 'CAP_TESTS_ALLOWED', True)         # the machinery below; off by default (Boris 11-17)


def test_reachability_tests_are_refused_by_default(monkeypatch):
    monkeypatch.setattr(intake, 'CAP_TESTS_ALLOWED', False)
    plan, why = intake.validate_request(_req(), PROFILE)
    assert plan is None and 'not run' in why and 'coverage test' in why
    plan, why = intake.validate_request(_req(objective={'kind': 'score'},
                                             criteria={'metric': 'best_minus_baseline', 'accept_at_least': 0.05,
                                                       'reject_below': 0.0}), PROFILE)
    assert plan is None and 'not run' in why                       # the score form of the same question too


def _req(**kw):
    r = {'request_id': 'R179a7', 'round_key': 'round_c33b09991611eeb2', 'question': 'cap on c33b',
         'objective': {'kind': 'cap', 'rs': 292, 'ri': 423, 'target_core': 0.89047},
         'bounds': {'assembly_region_padding': [13, 20]}, 'cats': {'recover_all_dangling_branches': [False, True]},
         'random': 300, 'hours': 1.5, 'inflight': 24,
         'criteria': {'metric': 'best_core_within_caps', 'accept_at_least': 0.8905, 'reject_below': 0.8875},
         'prediction': {'best_core_within_caps': [0.8875, 0.8895]}}
    r.update(kw)
    return r


@pytest.mark.parametrize('bad,needle', [
    ({'hours': 3}, 'hours'), ({'inflight': 40}, 'inflight'), ({'criteria': {'metric': 'proposals'}}, 'criteria'),
    ({'cats': {'pcr_indel_model': ['FOO']}}, 'cats'), ({'objective': {'kind': 'match'}}, 'objective'),
    ({'objective': {'kind': 'score'}}, 'needs a cap')])
def test_requests_are_validated_by_code(bad, needle):
    plan, why = intake.validate_request(_req(**bad), PROFILE)
    assert plan is None and needle in why


def test_a_valid_request_becomes_a_discovery_plan():
    plan, why = intake.validate_request(_req(), PROFILE)
    assert why is None and plan['mode'] == 'DISCOVERY' and plan['adapter'] == 'discovery_c'
    assert plan['author'] == 'search-agent' and plan['resources']['hours'] == 1.5
    assert plan['criteria'] == {'metric': 'best_core_within_caps', 'accept_at_least': 0.8905, 'reject_below': 0.8875,
                                'min_scored': 50}


def test_intake_needs_the_standing_authorization(store, home):
    gov = Governor(store, profile=PROFILE, problems=[])
    ctl = Controller(store, gov, {})
    (intake.inbox_dir() / 'R179a7.json').write_text(json.dumps(_req()))
    out = intake.ingest(store, ctl)
    assert 'no standing authorization' in out[0][1] and store.get('XREQ_R179a7') is None
    store.put_authorization('c_experiment', 'search-agent', 'Boris', '"yes, from now on ... without my confirm"', True)
    out = intake.ingest(store, ctl)
    e = store.get('XREQ_R179a7')
    assert out[0][1] == 'PLANNED XREQ_R179a7' and e['state'] == 'PLANNED' and e['rec']['plan']['authorization']['by'] == 'Boris'
    assert (intake.inbox_dir() / 'done' / 'R179a7.json').exists()
    assert intake.ingest(store, ctl) == []                          # nothing twice


def test_discovery_env_is_the_harness_settings(home):
    plan, _ = intake.validate_request(_req(seeds=[{'params': {'assembly_region_padding': 15}}]), PROFILE)
    env = DiscoveryCAdapter().env_for(plan, 'sa_au_X')
    assert env['INV_OBJ'] == 'cap' and env['INV_CAP_RS'] == '292.0' and env['INV_CAP_RI'] == '423.0'
    assert json.loads(env['INV_BOUNDS']) == {'assembly_region_padding': [13, 20]}
    assert json.loads(env['INV_CATS']) == {'recover_all_dangling_branches': [False, True]}
    assert env['INV_RANDOM_SEEDS'] == '300' and env['INV_EXTRA_SEEDS'] == 'seeds_sa_au_X.json'


def test_cap_evidence(home, tmp_path):
    rows = synth_rows(30)
    p = tmp_path / 'runs.jsonl'
    p.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
    (tmp_path / 'summary.json').write_text(json.dumps({'runs': {'runs': 31}, 'max_score': max(r['score'] for r in rows[1:])}))
    (tmp_path / 'harness.txt').write_text('INSTRUMENT OK\n')
    files = {'runs.jsonl': str(p), 'summary.json': str(tmp_path / 'summary.json'), 'harness.txt': str(tmp_path / 'harness.txt')}
    rs = sorted(r['prof']['region_fp_snp'] for r in rows[1:])[15]
    ri = 10 ** 6
    ev = evidence.validate_c_result(files, 400.0, objective={'kind': 'cap', 'rs': rs, 'ri': ri, 'target_core': 0.9})
    inside = [r for r in rows[1:] if r['prof']['region_fp_snp'] <= rs]
    assert ev['cap']['rows_inside'] == len(inside)
    assert ev['best_core_within_caps'] == max(r['core'] for r in inside)
    assert ev['best_core_minus_target'] == pytest.approx(ev['best_core_within_caps'] - 0.9)
