#!/usr/bin/env python3
"""ONE ARM OF A POLICY REPLAY on server C (the policy loop's "Run on C"; Boris 2026-12-02 "Compare the candidate and
incumbent policies from the same starting information with equal workers and wall time. Both choose using
live-available scores. Published truth judges their frozen picks.").

Runs inside run_arm.sh's namespace (the replay tree bound over /mnt/work/minos_subnet). The miner's own search --
solver_v2.orchestrator.solve_v2 on the real substrate (solve_config) -- runs a revealed round's FROZEN live inputs with
this arm's policy settings on --lanes local lanes of C's lane engine (GATK 4.5.0.0 byte for byte, the production scorer)
for --wall-min minutes. It picks its final config from LIVE scores (the recovered key, the live target estimate) exactly
as the live search picks; that frozen pick is then run once more and judged against the PUBLISHED key at the platform's
target count.

--data DIR: bam/input.bam(.bai); rec/{truth,mutations}.vcf.gz(.tbi) = the recovered key the live round had; pub/... =
the published key (read by the judge only); round.json (round_key, region, chrom, n_hat = the live estimate, t_true =
the platform's); origins.json ({'base': cfg, 'origins': [[name, cfg], ...]} = the live round's own seeds); seedgen/ (the
seed store as it was when the round started).
--settings FILE: the arm's whole MINOS_* environment (the live round's settings, scaled, with the replay overrides and
this arm's policy) -- applied before any solver module is imported.
--out DIR: status.json (progress), result.json, log.txt, smac3/round_<key>/trials.jsonl (the arm's trial store).
"""
import argparse
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path

HC = Path('/mnt/work/minos_subnet')                       # the replay tree (bound)
INV = Path('/mnt/work/minos_worktree/inv_c')
ENGINE_ROOT = INV / 'engine_root'


def jdump(path, obj):
    tmp = Path(str(path) + '.tmp')
    tmp.write_text(json.dumps(obj, indent=1, sort_keys=True, default=str))
    os.replace(tmp, path)


class Engine:
    """C's lane engine for one arm: config -> VCF (the production lane client); VCF -> metrics (production score_vcf)."""

    def __init__(self, data, run_dir, workers, mem_gb=40.0):
        import lane_engine as LE
        from templates.tool_params import validate_and_build_flags
        self.LE, self._flags = LE, validate_and_build_flags
        self.data, self.rd = Path(data), Path(run_dir)
        self.rj = json.loads((self.data / 'round.json').read_text())
        self.region, self.chrom = self.rj['region'], self.rj['chrom']
        (self.rd / 'work').mkdir(parents=True, exist_ok=True)
        bam = self.rd / 'input.bam'
        if not bam.exists():
            os.symlink(self.data / 'bam' / 'input.bam', bam)
            os.symlink(self.data / 'bam' / 'input.bam.bai', str(bam) + '.bai')
        self.bam = bam
        self.inst = LE.Install(ENGINE_ROOT, (INV / 'engine_key.txt').read_text().strip())
        assert (self.inst.verdict() or {}).get('status') == 'pass', self.inst.verdict()
        self.lane = LE.Lane(ENGINE_ROOT, HC, self.rd, bam=str(bam), region=self.region, chrom=self.chrom,
                            python=sys.executable, workers=workers, mem_gb=mem_gb)
        st, v = self.lane.state()
        t_wait = time.time() + 900
        while st == 'installing' and time.time() < t_wait:
            time.sleep(10)
            st, v = self.lane.state()
        assert st == 'pass', (st, v)
        self.lane.ensure_server(time.time() + 600)
        self.scorer = LE.install_scorer(self.inst)
        assert self.scorer.get('shim'), self.scorer
        self.ref = f'datasets/reference/{self.chrom}/{self.chrom}.fa'
        self.sdf = f'datasets/reference/{self.chrom}/{self.chrom}.sdf'
        self._n, self._lk = 0, threading.Lock()

    def call(self, cfg, tag=None):
        with self._lk:
            self._n += 1
            n = self._n
        tag = tag or f'r{n}'
        r = self._flags('gatk', dict(cfg))
        if not r.get('valid'):
            return None
        flags = ' '.join(' '.join(str(x).split()) for x in r['flags'])
        w = self.rd / 'work' / tag
        w.mkdir(parents=True, exist_ok=True)
        out = w / f'gatk_{tag}.vcf.gz'
        res = self.lane.run(tag, flags, str(out), time.time() + 1200)
        return (res.path or str(out)) if res.kind == 'vcf' else None

    def score(self, vcf, truth, muts):
        from utils.scoring import HappyScorer
        return HappyScorer().score_vcf(truth_vcf=str(truth), query_vcf=str(vcf), reference_fasta=self.ref,
                                       region=self.region, reference_sdf=self.sdf, mutations_vcf=str(muts))

    @staticmethod
    def v2(metrics, n):
        from utils.scoring import AdvancedScorer
        counts, rfp = (metrics or {}).get('v2_class_counts'), (metrics or {}).get('region_fp_total')
        if counts is None or rfp is None or not n:
            return None
        m = dict(metrics)
        m['fp_per_target'] = float(rfp) / max(float(n), 1.0)
        return AdvancedScorer.compute_score_v2(m, counts)

    def close(self):
        try:
            self.LE._stop_server(self.lane)
        except Exception:                                          # noqa: BLE001
            pass


def core_of(m):
    from utils.scoring import difficulty_weighted_f1
    c = (m or {}).get('v2_class_counts')
    return difficulty_weighted_f1(c) if c else None


def curve_of(trials, t0, step=1.0):
    """[(minute, best live score so far)] of the arm's trial store, and the evaluation count."""
    done = []
    try:
        for ln in open(trials):
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get('event') == 'DONE' and r.get('score') is not None and not r.get('failed') and r.get('finish_ts'):
                done.append((float(r['finish_ts']), float(r['score'])))
    except OSError:
        return [], 0
    done.sort()
    out, best, i, m = [], None, 0, 0
    while done and t0 + 60 * m <= done[-1][0] + 60:
        while i < len(done) and done[i][0] <= t0 + 60 * m:
            best = done[i][1] if best is None else max(best, done[i][1])
            i += 1
        out.append([m, best])
        m += step
    return out, len(done)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--data', required=True)
    ap.add_argument('--arm', required=True)
    ap.add_argument('--settings', required=True)
    ap.add_argument('--lanes', type=int, required=True)
    ap.add_argument('--wall-min', type=float, required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--seed', type=int, default=1234)
    a = ap.parse_args()
    out, data = Path(a.out), Path(a.data)
    out.mkdir(parents=True, exist_ok=True)
    status = {'arm': a.arm, 'state': 'starting', 'pid': os.getpid(), 'started': time.time()}
    jdump(out / 'status.json', status)
    logf = open(out / 'log.txt', 'a', buffering=1)

    def log(*x):
        logf.write(time.strftime('%H:%M:%SZ ', time.gmtime()) + ' '.join(str(y) for y in x) + '\n')

    try:
        settings = json.loads(Path(a.settings).read_text())
        for k in [k for k in os.environ if k.startswith('MINOS_')]:
            del os.environ[k]
        os.environ.update({k: str(v) for k, v in settings.items()})
        os.environ['MINOS_V2_SMAC_DIR'] = str(out / 'smac3')
        os.environ['MINOS_V2_EVAL_LOG'] = str(out / 'evals.jsonl')
        os.environ['MINOS_V2_WAVE_LOG'] = str(out / 'waves.jsonl')
        os.environ['MINOS_V2_C_SUBMIT_DIR'] = str(out / 'c_submit')
        os.environ['MINOS_V2_SEEDGEN_DIR'] = str(data / 'seedgen')
        mf = data / 'minos_files'                              # not round-specific; into the overlay (discarded)
        if mf.exists():
            import shutil
            for src in mf.rglob('*'):
                if src.is_file():
                    dst = Path('/mnt/work/minos') / src.relative_to(mf)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
        os.chdir(str(HC))
        sys.path[:0] = [str(HC / 'scripts'), str(HC)]
        rj = json.loads((data / 'round.json').read_text())
        org = json.loads((data / 'origins.json').read_text())
        eng = Engine(data, out / 'engine', workers=a.lanes)
        status.update(state='engine ready', engine_ready=time.time())
        jdump(out / 'status.json', status)
        import solve_config as SC                                  # the miner's real substrate
        from solver_v2.orchestrator import solve_v2
        rec_truth, rec_muts = data / 'rec' / 'truth.vcf.gz', data / 'rec' / 'mutations.vcf.gz'
        n_hat = float(rj['n_hat'])

        def caller(cfg, tag, cap=None):
            return eng.call(cfg, tag)

        def scorer(vcf, truth, muts):
            return eng.score(vcf, truth, muts)

        def janitor(stop):
            """Run directories older than 10 minutes go (the search reads a VCF only right after its run; the judge
            re-runs the pick), so an arm's disk stays a few minutes of VCFs."""
            import shutil
            while not stop.wait(60):
                cut = time.time() - 600
                for d in (out / 'engine' / 'work').glob('*'):
                    try:
                        if d.is_dir() and d.stat().st_mtime < cut:
                            shutil.rmtree(d, ignore_errors=True)
                    except OSError:
                        pass
        _stop = threading.Event()
        threading.Thread(target=janitor, args=(_stop,), daemon=True).start()

        def adv(m):
            return Engine.v2(m, n_hat)

        t0 = time.time()
        deadline = t0 + 60.0 * a.wall_min
        status.update(state='searching', t0=t0, deadline=deadline)
        jdump(out / 'status.json', status)
        best_cfg, best, info = solve_v2(
            dict(org['base']), bam=str(eng.bam), region=rj['region'], truth=str(rec_truth), muts=str(rec_muts),
            chrom=rj['chrom'], deadline=deadline, workdir=str(out / 'work' / rj['round_key']), lanes=a.lanes, log=log,
            max_rounds=None, seed=a.seed, caller=caller, scorer=scorer, adv_score=adv, sc=SC,
            origins=[(n, dict(c)) for n, c in org.get('origins') or ()], warm_configs=())
        t1 = time.time()
        _stop.set()
        trials = out / 'smac3' / rj['round_key'] / 'trials.jsonl'
        curve, n_done = curve_of(trials, t0)
        status.update(state='judging', searched_s=round(t1 - t0, 1), evaluations=n_done, best_live=best)
        jdump(out / 'status.json', status)
        # THE JUDGE: the frozen pick, run once more, scored on the PUBLISHED key at the platform's target count
        vcf = eng.call(best_cfg, 'judge')
        has_pub = (data / 'pub' / 'truth.vcf.gz').exists() and rj.get('t_true')
        pub_m = eng.score(vcf, data / 'pub' / 'truth.vcf.gz', data / 'pub' / 'mutations.vcf.gz') if (vcf and has_pub) else None
        live_m = eng.score(vcf, rec_truth, rec_muts) if vcf else None
        res = {'arm': a.arm, 'round_key': rj['round_key'], 'region': rj['region'], 'lanes': a.lanes,
               'wall_min': a.wall_min, 'searched_s': round(t1 - t0, 1), 'evaluations': n_done,
               'pick': {'cfg': best_cfg, 'live_score_search': best, 'live_score_rerun': Engine.v2(live_m, n_hat),
                        'published_score': Engine.v2(pub_m, float(rj['t_true'])) if pub_m else None,
                        'published_core': core_of(pub_m),
                        'published_region_fp': (pub_m or {}).get('region_fp_total') if pub_m else None,
                        'judge_vcf_ok': bool(vcf)},
               'curve': curve, 'minute5': dict((m, v) for m, v in curve).get(5),
               'settings_sha256': __import__('hashlib').sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest(),
               'n_hat': n_hat, 't_true': rj['t_true'], 'finished': time.time()}
        jdump(out / 'result.json', res)
        status.update(state='done', finished=time.time(), published=res['pick']['published_score'])
        jdump(out / 'status.json', status)
        eng.close()
        return 0
    except Exception as e:                                         # noqa: BLE001
        status.update(state='failed', why=f'{type(e).__name__}: {e}', trace=traceback.format_exc()[-4000:])
        jdump(out / 'status.json', status)
        log('FAILED', status['why'])
        return 1


if __name__ == '__main__':
    sys.exit(main())
