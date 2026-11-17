"""Field match (Boris 11-17 option 1): the harness's default objective (distance to the winner's call set), its default
starts plus extra random draws, an exact match read from the harness log."""
import json
from pathlib import Path

from conftest import SCORER
from sa_auto import fieldmatch as FM
from sa_auto.adapters.confirm_c import DiscoveryCAdapter
from sa_auto.adapters.fake import synth_rows

T = 400.0


def _plan():
    return {'kind': 'field_match', 'objective_spec': {'kind': 'match'}, 'random': 200, 'published_T': T,
            'winner_score': 99.0, 'winner_profile': {'region_fp_snp': 400.0, 'region_fp_indel': 400.0},
            'ours_published': 80.0, 'resources': {'hours': 1.75, 'inflight': 24}}


def test_match_env_is_the_harness_default_objective():
    env = DiscoveryCAdapter().env_for(_plan(), 'sa_au_X')
    assert 'INV_OBJ' not in env and 'INV_MULTI' not in env and 'INV_SKIP_SEEDS' not in env   # its defaults
    assert env['INV_RANDOM_SEEDS'] == '200' and env['INV_SCORERS'] == '12'
    env = DiscoveryCAdapter().env_for(dict(_plan(), skip_default_seeds=True,
                                           objective_spec={'kind': 'match', 'multi': True}), 'sa_au_X')
    assert env['INV_MULTI'] == '1' and env['INV_SKIP_SEEDS'] == '1'


def _files(tmp_path, matched):
    rows = synth_rows(30, scorer_path=SCORER, t=T)
    for i, r in enumerate(rows):
        r['L'] = 100.0 - i                                     # the last row is the nearest
    (tmp_path / 'runs.jsonl').write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
    (tmp_path / 'summary.json').write_text(json.dumps({'runs': {'runs': 31},
                                                       'max_score': max(r['score'] for r in rows[1:])}))
    (tmp_path / 'harness.txt').write_text('INSTRUMENT OK\n' + ('## FIELD MATCH rank 1 ...\n' if matched else '') +
                                          f'## 09:00:00Z END runs 31 minutes 1.0 match {matched} best L 70.0\n')
    return {n: str(tmp_path / n) for n in ('runs.jsonl', 'summary.json', 'harness.txt')}, rows


def test_validate_reads_the_match_and_the_nearest_row(tmp_path):
    files, rows = _files(tmp_path, False)
    ev = FM.validate(files, _plan(), scorer_path=SCORER)
    assert ev['field_match_found'] == 0.0 and ev['best_L'] == 70.0 and ev['nearest_params'] == rows[-1]['params']
    assert ev['nearest_profile_minus_winner']['region_fp_snp'] == rows[-1]['prof']['region_fp_snp'] - 400.0
    assert ev['end_line'].startswith('END runs 31')
    files2, _ = _files(tmp_path / 'm' if (tmp_path / 'm').mkdir() is None else tmp_path, True)
    assert FM.validate(files2, _plan(), scorer_path=SCORER)['field_match_found'] == 1.0
