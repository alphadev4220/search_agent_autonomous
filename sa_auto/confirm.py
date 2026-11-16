"""CONFIRMATION mode: live-information-only decisions, assessed afterwards on the published truth.

The existing C harness (h/sa_search.py) scores against <data dir>/pub/{truth,mutations}.vcf.gz at round.json t_true and
reads field.json (the field's PUBLISHED metrics) for its target / instrument -- i.e. it is DISCOVERY as it stands. It
needs no code change for confirmation if it is pointed at a LIVE VARIANT of the round's data directory:
    pub/truth.vcf.gz, pub/mutations.vcf.gz   <- the RECOVERED key A had in the round (truth/round_<key>/)
    round.json t_true                        <- the T the live search priced false calls with (from our trial rows)
    field.json                               <- ONE entry: our submission with its LIVE metrics (no competitor)
With objective 'score' only (cap / match read the field), every row the harness writes is then a LIVE score, and the
INSTRUMENT check reproduces our live local score. The method chooses its final config from those rows; only after that
is the chosen config scored on the published key (a seeds-only screen on the normal data directory).

Not yet exercised on C: a live-variant run needs C time, which waits for an approved budget profile. build_live_variant()
and check_no_leak() run locally (dry run) and are tested.
"""
import gzip
import hashlib
import json
import os
import shutil
from pathlib import Path

from .scoring import sha256_file


#: round.json keys a live variant may not carry (published or post-reveal): ours = our PUBLISHED score
POST_REVEAL_KEYS = ('winner', 'winner_hk', 'winner_rs', 'winner_ri', 'rank', 'ours')


def freeze_method(method):
    """The method's identity: its generator content hash, its parameters, its selection rule. Frozen before any test."""
    blob = json.dumps(method, sort_keys=True).encode()
    return dict(method, method_hash=hashlib.sha256(blob).hexdigest())


def live_T_from_trials(trials_path, config_id):
    """The T the live search used for our submitted config: region_fp_total / fp_per_target on its DONE row."""
    with open(trials_path) as f:
        for ln in f:
            if config_id not in ln or '"DONE"' not in ln:
                continue
            r = json.loads(ln)
            if r.get('event') == 'DONE' and r.get('config_id') == config_id and r.get('fp_per_target'):
                return float(r['region_fp_total']) / float(r['fp_per_target']), r
    return None, None


def build_live_variant(src_data, recovered_dir, live_T, our_sub, our_live_metrics, dest):
    """A local live-only copy of a harness data directory (dest). Returns its manifest (file hashes + provenance)."""
    src_data, recovered_dir, dest = Path(src_data), Path(recovered_dir), Path(dest)
    if dest.exists():
        shutil.rmtree(dest)
    (dest / 'pub').mkdir(parents=True)
    for f in ('truth.vcf.gz', 'truth.vcf.gz.tbi', 'mutations.vcf.gz', 'mutations.vcf.gz.tbi'):
        s = recovered_dir / f
        if not s.exists():
            raise FileNotFoundError(f'recovered key file missing: {s}')
        shutil.copyfile(s, dest / 'pub' / f)
    rj = json.loads((src_data / 'round.json').read_text())
    removed = [k for k in POST_REVEAL_KEYS if k in rj]
    for k in POST_REVEAL_KEYS:
        rj.pop(k, None)                                    # post-reveal facts: removed (the harness reads none of them)
    rj['t_true'] = float(live_T)
    # the engine ALSO prices a 'local' score at n_hat (eng.py): in a live variant it is the live T too, never the
    # published count (the independent review of the first calibration caught n_hat = the published T)
    rj['n_hat'] = float(live_T)
    rj['removed_post_reveal_keys'] = removed
    rj['t_source'] = 'LIVE estimate (region_fp_total / fp_per_target of our submitted config)'
    rj['our_sub'] = our_sub
    (dest / 'round.json').write_text(json.dumps(rj, indent=1, sort_keys=True))
    (dest / 'field.json').write_text(json.dumps([{'sub': our_sub, 'hk': 'ours-live', 'tool': 'gatk',
                                                  'm': our_live_metrics}], indent=1, sort_keys=True))
    for f in ('meta.json', 'ours_cfg.json'):
        if (src_data / f).exists():
            shutil.copyfile(src_data / f, dest / f)
    man = {'files': {str(p.relative_to(dest)): sha256_file(p) for p in sorted(dest.rglob('*')) if p.is_file()},
           'provenance': {'pub': f'recovered key {recovered_dir}', 't_true': 'live estimate',
                          'field': 'our live row only'}}
    (dest / 'variant_manifest.json').write_text(json.dumps(man, indent=1, sort_keys=True))
    return man


def check_no_leak(variant_dir, published_dir=None):
    """Raises AssertionError when the live variant carries anything post-reveal."""
    v = Path(variant_dir)
    rj = json.loads((v / 'round.json').read_text())
    for k in POST_REVEAL_KEYS:
        assert k not in rj, f'round.json still has the post-reveal key {k}'
    assert 'LIVE' in str(rj.get('t_source')), 't_true is not marked as the live estimate'
    assert 'n_hat' not in rj or float(rj['n_hat']) == float(rj['t_true']), 'n_hat is not the live T'
    field = json.loads((v / 'field.json').read_text())
    assert len(field) == 1 and field[0]['hk'] == 'ours-live', 'field.json must hold only our live row'
    man = json.loads((v / 'variant_manifest.json').read_text())
    assert man['provenance']['pub'].startswith('recovered key'), 'pub/ is not the recovered key'
    if published_dir:
        pub = Path(published_dir)
        for f in ('truth.vcf.gz', 'mutations.vcf.gz'):
            if (pub / f).exists() and _records(pub / f) == _records(v / 'pub' / f):
                man.setdefault('notes', []).append(f'{f}: recovered == published record for record (recovery exact)')
    return True


def _records(path):
    with gzip.open(path, 'rt') as f:
        return [ln for ln in f if not ln.startswith('#')]


def choose_final(live_rows):
    """The ordinary final-score selection on LIVE scores: the best live score wins; ties go to the earliest row."""
    ok = [r for r in live_rows if r.get('score') is not None and r.get('kind', 'vcf') == 'vcf']
    if not ok:
        return None
    return max(ok, key=lambda r: (r['score'], -int(r.get('i') or 0)))


def run_protocol(method, rounds, criteria):
    """Confirmation over several UNSEEN rounds.

    rounds: [{'round_key', 'live_rows': [...], 'baseline_published': float, 'published_of': {config_hash: score},
              'cost': {...}, 'baseline_cost': {...}}]
    Decisions (proposals, adaptation, the final choice) read live_rows only. published_of is consulted AFTER the
    choice, to assess it. criteria (frozen beforehand): {'min_rounds', 'min_mean_gain', 'max_losses'}."""
    method = freeze_method(method)
    per = []
    for rd in rounds:
        chosen = choose_final(rd['live_rows'])
        decision = {'round_key': rd['round_key'], 'chosen': None if chosen is None else
                    hashlib.sha256(json.dumps(chosen['params'], sort_keys=True).encode()).hexdigest()[:16],
                    'live_score': None if chosen is None else chosen['score']}
        assess = None
        if chosen is not None:
            pub = rd['published_of'].get(decision['chosen'])
            if pub is not None:
                assess = {'published': pub, 'baseline_published': rd['baseline_published'],
                          'gain': pub - rd['baseline_published'],
                          'same_budget': rd.get('cost') == rd.get('baseline_cost')}
        per.append({'decision': decision, 'assessment': assess})
    gains = [p['assessment']['gain'] for p in per if p['assessment']]
    losses = sum(1 for g in gains if g < 0)
    mean = sum(gains) / len(gains) if gains else None
    sd = (sum((g - mean) ** 2 for g in gains) / (len(gains) - 1)) ** 0.5 if len(gains) > 1 else None
    se = sd / len(gains) ** 0.5 if sd is not None else None
    verdict = ('meets' if gains and len(gains) >= criteria['min_rounds'] and mean >= criteria['min_mean_gain']
               and losses <= criteria['max_losses'] else 'fails' if gains and len(gains) >= criteria['min_rounds']
               else 'inconclusive')
    return {'method_hash': method['method_hash'], 'per_round': per, 'n': len(gains), 'mean_gain': mean,
            'se': se, 'losses': losses, 'wins': sum(1 for g in gains if g > 0), 'verdict': verdict,
            'unequal_budget_rounds': sum(1 for p in per if p['assessment'] and not p['assessment']['same_budget'])}


def decisions_only(report):
    """The decision part of a protocol report (what must not depend on published values)."""
    return [p['decision'] for p in report['per_round']]
