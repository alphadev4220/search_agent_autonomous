"""BUILD (the autonomy's fourth act, Boris 2026-12-03 "I want the langgraph agent do everything without me"): a CODE
proposal becomes a commit on a branch of the live repository, tested on C and registered with `built` -- no operator.

  1. WORKTREE  /mnt/work/minos_worktree/policy_build/<cycle>, branch policy-build/<cycle>, at the live HEAD (the live
               working tree is never touched; the commit lands in the shared object store, so load.sh can fast-forward).
  2. SESSION   the policy-builder agent: Read / Grep / Glob / Edit / Write only, no shell; its working directory is the
               worktree and acceptEdits lets it write there (and in its packet folder), nowhere else. Final message:
               {"switches": {K: V}, "marker": "...", "files": [...], "tests": [...], "summary": "..."}.
  3. CHECKS    (code) only scripts/ and tests/ changed, nothing deleted; every switch is MINOS_V2_* and read by the new
               code; the commit is made by code.
  4. TESTS     the FULL suite on C (c_side/run_suite.sh: the deploy agent's isolation) at the built commit, and once per
               base commit at the live HEAD (its failures cached as the known list): no new failure, the builder's own
               tests ran and passed. The suites start only under a governor reservation (cbudget.py, Boris 2026-12-03).
  REVISE      a requirement added to a build in progress (cli revise-build): the builder edits on top, tests re-run.
  5. REGISTER  the commit cloned to trees/<commit> on C; loop.built(cycle, commit, tree, switches, marker) -> the C smoke
               run, the review and the approval go on as for any change.
A failed check or test run gets ONE fix session with the failure; a second failure closes the cycle ('BUILD: ...').
State: policy/builds/<cycle>.json.
"""
import json
import shlex
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from .. import config as C
from . import capture as CP

LIVE = Path('/mnt/work/minos_subnet')
BUILD_ROOT = Path('/mnt/work/minos_worktree/policy_build')
RC = '/mnt/work/minos_worktree/policy_replay'                # on C
SUITE_TIMEOUT_S = 3000
MAX_ATTEMPTS = 2
ALLOWED = ('scripts/', 'tests/')
GIT_ID = ['-c', 'user.name=root', '-c', 'user.email=root@m28921.contaboserver.net']
TRAILER = 'Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>'


def builds_dir():
    return C.ROOT / 'policy' / 'builds'


def known_dir():
    return C.ROOT / 'policy' / 'known_failures'


def _git(*args, cwd=None, raw=False):
    r = subprocess.run(['git', '-C', str(cwd or LIVE)] + list(args), capture_output=True, text=True, timeout=300)
    return r.returncode, (r.stdout if raw else r.stdout.strip()), r.stderr.strip()


def needs_build(vals):
    plan = vals.get('c_plan') or {}
    cand = plan.get('candidate') or {}
    return bool(cand.get('code')) and not cand.get('built_commit') and not vals.get('closed') \
        and 'a code change' in (vals.get('wait') or '')


def check_answer(a):
    if not isinstance(a, dict):
        return 'no answer'
    sw = a.get('switches')
    if not isinstance(sw, dict) or not sw:
        return 'no switches'
    bad = [k for k in sw if not str(k).startswith('MINOS_V2_')]
    if bad:
        return f'switches outside MINOS_V2_*: {bad}'
    if not isinstance(a.get('tests'), list) or not a['tests']:
        return 'no tests named'
    return None


def changed_paths(wt):
    """[(status, path)] of the worktree against its HEAD, untracked files included."""
    rc, out, err = _git('status', '--porcelain', '--untracked-files=all', cwd=wt, raw=True)   # the leading column counts
    if rc != 0:
        raise RuntimeError(f'git status: {err[:200]}')
    rows = []
    for ln in out.splitlines():
        st, path = ln[:2], ln[3:]
        if ' -> ' in path:
            path = path.split(' -> ', 1)[1]
        rows.append((st, path.strip('"')))
    return rows


def check_paths(rows):
    outside = [p for _s, p in rows if not p.startswith(ALLOWED)]
    deleted = [p for s, p in rows if 'D' in s]
    if outside:
        return f'changes outside scripts/ and tests/: {outside[:6]}'
    if deleted:
        return f'deleted files: {deleted[:6]}'
    if not rows:
        return 'nothing changed'
    return None


def junit_fails(xml_text):
    """-> (total, {failed or errored case id}, {case id: message})"""
    root = ET.fromstring(xml_text)
    total, fails, msgs = 0, set(), {}
    for c in root.iter('testcase'):
        total += 1
        k = f"{c.get('classname', '')}::{c.get('name', '')}"
        bad = c.find('failure') if c.find('failure') is not None else c.find('error')
        if bad is not None:
            fails.add(k)
            msgs[k] = ((bad.get('message') or '') + '\n' + (bad.text or ''))[-1500:]
    return total, fails, msgs


def _module_of(test_path):
    return test_path.replace('/', '.')[:-3] if test_path.endswith('.py') else test_path.replace('/', '.')


def ran_all(xml_text, own_modules):
    """Did every test module the builder named run (a testcase whose classname is the module or inside it)?"""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return False
    classes = {c.get('classname', '') for c in root.iter('testcase')}
    return bool(own_modules) and all(any(cl == m or cl.startswith(m + '.') for cl in classes) for m in own_modules)


class CSide:
    """C-side steps (tests inject a fake)."""

    def __init__(self):
        from ..adapters import ctest as CT
        self.CT = CT

    def ssh(self, cmd, timeout=300):
        r = subprocess.run(['ssh'] + self.CT.SSH_OPTS + [self.CT.HOST, cmd], capture_output=True, text=True,
                           timeout=timeout)
        return r.returncode, r.stdout, r.stderr

    def put(self, src, dst, timeout=1800):
        r = subprocess.run(['rsync', '-a', '-e', 'ssh ' + ' '.join(self.CT.SSH_OPTS), str(src), f'{self.CT.HOST}:{dst}'],
                           capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError(f'rsync {src} -> {dst}: {r.stderr.strip()[:300]}')

    def install(self):
        self.ssh(f'mkdir -p {RC}/h {RC}/suites {RC}/trees')
        self.put(Path(__file__).parent / 'c_side' / 'run_suite.sh', f'{RC}/h/run_suite.sh')

    def bundle_to(self, sha, name):
        """The history up to `sha` as a git bundle in suites/<name>/tree.bundle on C. A bundle carries REFS (a bare
        sha makes an empty one): a temporary ref names the commit while the bundle is written, then goes."""
        tmp = builds_dir() / f'{name}.bundle'
        tmp.parent.mkdir(parents=True, exist_ok=True)
        ref = f'refs/policy-bundle/{name}'
        rc, _o, err = _git('update-ref', ref, sha)
        if rc != 0:
            raise RuntimeError(f'update-ref {ref} {sha}: {err[:200]}')
        try:
            rc, _o, err = _git('bundle', 'create', str(tmp), ref)
        finally:
            _git('update-ref', '-d', ref)
        if rc != 0:
            raise RuntimeError(f'git bundle {sha}: {err[:200]}')
        try:
            self.ssh(f'mkdir -p {RC}/suites/{name}')
            self.put(tmp, f'{RC}/suites/{name}/tree.bundle')
        finally:
            tmp.unlink(missing_ok=True)

    def start_suite(self, name, sha):
        self.install()
        self.bundle_to(sha, name)
        rc, out, err = self.ssh(f'bash {RC}/h/run_suite.sh {shlex.quote(name)} {shlex.quote(sha)} {SUITE_TIMEOUT_S}')
        if rc not in (0, 3):
            raise RuntimeError(f'run_suite {name}: rc {rc}: {(out + err).strip()[-300:]}')
        return out.strip()

    def suite_state(self, name):
        d = f'{RC}/suites/{name}'
        rc, out, _e = self.ssh(f'cat {d}/rc 2>/dev/null; echo; [ -e {d}/pid ] && kill -0 $(cat {d}/pid) 2>/dev/null '
                               f'&& echo ALIVE; tail -2 {d}/pytest.log 2>/dev/null')
        lines = out.splitlines()
        if lines and lines[0].strip().lstrip('-').isdigit():
            return {'state': 'done', 'rc': int(lines[0].strip()), 'tail': ' '.join(lines[1:])[-300:]}
        if 'ALIVE' in out:
            return {'state': 'running', 'tail': ' '.join(lines[-2:])[-200:]}
        return {'state': 'died', 'tail': out[-300:]}

    def junit(self, name):
        rc, out, err = self.ssh(f'cat {RC}/suites/{name}/junit.xml', timeout=300)
        if rc != 0 or not out.strip():
            raise RuntimeError(f'no junit report for {name}: {err[:200]}')
        return out

    def make_tree(self, sha, short, suite_name):
        """trees/<short> on C: a clean clone of the built commit (the replay's tree), from the suite's bundle."""
        t = f'{RC}/trees/{short}'
        b = f'{RC}/suites/{suite_name}/tree.bundle'
        rc, out, err = self.ssh(f'[ -d {t}/scripts/solver_v2 ] || (git init -q {t} && git -C {t} fetch -q {b} '
                                f'"+refs/*:refs/*" && git -C {t} checkout -q --detach {sha}) && git -C {t} rev-parse HEAD')
        if rc != 0 or not out.strip().startswith(sha[:7]):
            raise RuntimeError(f'tree {t}: {(out + err).strip()[-300:]}')
        return t


class Builder:
    """The autonomy's build act: step(loop, cycle, vals) moves one cycle's build one stage per tick."""

    def __init__(self, sessions, cside=None, clock=time.time, budget=None):
        self.sessions = sessions
        self.c = cside or CSide()
        self.clock = clock
        self.budget = budget                          # cbudget.CBudget: the suites hold a governor reservation

    def _path(self, cid):
        return builds_dir() / f'{cid}.json'

    def _load(self, cid):
        try:
            return json.loads(self._path(cid).read_text())
        except (OSError, ValueError):
            return None

    def _save(self, cid, bs):
        CP.write_json_atomic(self._path(cid), bs)

    def __call__(self, loop, cid, vals):
        if not needs_build(vals):
            return None
        bs = self._load(cid) or {'cycle': cid, 'stage': 'new', 'attempt': 1, 'created': self.clock(), 'history': []}
        try:
            return getattr(self, '_' + bs['stage'])(loop, cid, vals, bs)
        except Exception as e:  # noqa: BLE001 -- a transient error (ssh, git) is retried on the next tick
            bs.setdefault('errors', []).append({'at': self.clock(), 'stage': bs['stage'],
                                                'why': f'{type(e).__name__}: {str(e)[:300]}'})
            self._save(cid, bs)
            if len(bs['errors']) >= 6:
                return self._fail(loop, cid, bs, f'{bs["stage"]}: {type(e).__name__}: {str(e)[:200]} (6 errors)',
                                  defect=True)
            return {'act': 'build-error', 'cycle': cid, 'stage': bs['stage'], 'why': f'{type(e).__name__}: {e}'}

    # ---- stages --------------------------------------------------------------------------------------------------
    def _new(self, loop, cid, vals, bs):
        rc, base, err = _git('rev-parse', 'HEAD')
        if rc != 0:
            raise RuntimeError(f'live HEAD: {err[:200]}')
        wt = BUILD_ROOT / cid
        branch = f'policy-build/{cid}'
        if not wt.exists():
            BUILD_ROOT.mkdir(parents=True, exist_ok=True)
            rc, _o, err = _git('worktree', 'add', '-q', '-b', branch, str(wt), base)
            if rc != 0:
                raise RuntimeError(f'worktree add: {err[:300]}')
        bs.update(base=base, worktree=str(wt), branch=branch)
        return self._ask(loop, cid, vals, bs, failure=None)

    def _ask(self, loop, cid, vals, bs, failure, revision=None):
        from .. import review as RV
        d = RV.packet_dir(cid)
        if (d / 'build_session.json').exists() or (d / 'build.json').exists():   # an earlier session: kept aside
            arch = d / f'build_try{1 + sum(1 for x in d.glob("build_try*"))}'
            arch.mkdir(parents=True, exist_ok=True)
            for f in list(d.glob('build_*')):
                if f.is_file():
                    f.rename(arch / f.name)
            if (d / 'build.json').exists():
                (d / 'build.json').rename(arch / 'build.json')
        p = vals['proposal']
        packet = {'task': 'build', 'cycle': cid, 'worktree': bs['worktree'], 'branch': bs['branch'],
                  'base_commit': bs['base'], 'attempt': bs['attempt'],
                  'proposal': {k: p.get(k) for k in ('proposal_id', 'role', 'policy_change', 'mechanism', 'expected',
                                                     'reject_if', 'acts_in', 'smoke')},
                  'diagnosis': {k: (vals.get('diagnosis') or {}).get(k) for k in ('opportunity', 'decision', 'role')},
                  'contract': CONTRACT, 'previous_failure': failure,
                  'revision': revision, 'committed': bs.get('commit')}
        r = self.sessions.request('build', cid, packet, author='policy-autonomy')
        if r.get('state') == 'refused':
            return {'act': 'build-wait', 'cycle': cid, 'why': f'builder session refused: {r.get("why")}'}
        bs['stage'] = 'session'
        bs['history'].append({'at': self.clock(), 'event': f'session {bs["attempt"]} started'})
        self._save(cid, bs)
        from .autonomy import journal
        return journal({'act': 'build-session', 'cycle': cid, 'attempt': bs['attempt'], 'worktree': bs['worktree']})

    def _session(self, loop, cid, vals, bs):
        a = self.sessions.collect('build', cid)
        if a is None:
            return None
        if a.get('_failed'):
            return self._retry(loop, cid, vals, bs, f'the builder session failed: {a.get("_why")}')
        err = check_answer(a)
        if err:
            return self._retry(loop, cid, vals, bs, f'the builder\'s answer: {err}')
        wt = Path(bs['worktree'])
        rows = changed_paths(wt)
        err = check_paths(rows)
        if err:
            return self._retry(loop, cid, vals, bs, f'the builder\'s edits: {err}')
        _git('add', '-A', '--', *ALLOWED, cwd=wt)
        msg = (f'policy build {cid} (attempt {bs["attempt"]}): {str(a.get("summary") or "")[:150]}\n\n'
               f'Proposal {vals["proposal"]["proposal_id"]}; switches {json.dumps(a["switches"], sort_keys=True)}; '
               f'built by the policy-builder session, committed and tested by code.\n\n{TRAILER}')
        rc, _o, err = _git(*GIT_ID, 'commit', '-q', '-m', msg, cwd=wt)
        if rc != 0:
            raise RuntimeError(f'commit: {err[:300]}')
        _rc, sha, _e = _git('rev-parse', 'HEAD', cwd=wt)
        from .replay import has_consumer
        unread = [k for k in a['switches'] if not has_consumer(sha, k)]
        if unread:
            return self._retry(loop, cid, vals, bs, f'no code reads the switches {unread}')
        bs.update(stage='queued', commit=sha, answer={k: a.get(k) for k in ('switches', 'marker', 'files', 'tests',
                                                                            'summary')})
        bs['suites'] = {'built': f'XPOLT_{cid}_{sha[:8]}'}
        if self.known(bs['base']) is None:
            bs['suites']['base'] = f'XPOLT_base_{bs["base"][:12]}'
        bs['history'].append({'at': self.clock(), 'event': f'committed {sha[:10]}'})
        self._save(cid, bs)
        return self._queued(loop, cid, vals, bs)

    def _queued(self, loop, cid, vals, bs):
        """The suites start once the governor grants C (one job on C at a time, the daily and per-job hours)."""
        exp = bs['suites']['built']
        if self.budget is not None and not self.budget.holds(exp):
            hours = SUITE_TIMEOUT_S / 3600.0 + 0.1
            rid, why = self.budget.reserve(exp, hours, len(bs['suites']), ram_gb=16.0)
            if rid is None:
                return {'act': 'build-wait', 'cycle': cid, 'why': f'C budget: {why}'}
            bs['reservation'] = {'id': rid, 'hours': round(hours, 3), 'at': self.clock()}
        for k, name in bs['suites'].items():
            if k == 'base':
                st = self.c.suite_state(name)
                if st.get('state') == 'running' or (st.get('state') == 'done' and st.get('rc') in (0, 1)):
                    continue                          # the base's suite is running or done already: reused
            self.c.start_suite(name, bs['commit'] if k == 'built' else bs['base'])
        bs['stage'] = 'testing'
        bs['history'].append({'at': self.clock(), 'event': f'suites {sorted(bs["suites"])} on C'})
        self._save(cid, bs)
        from .autonomy import journal
        return journal({'act': 'build-test', 'cycle': cid, 'commit': bs['commit'], 'suites': bs['suites']})

    def _release(self, bs, why):
        if self.budget is not None and bs.get('suites'):
            try:
                self.budget.release(bs['suites']['built'], why)
            except Exception:  # noqa: BLE001
                pass

    def revise(self, loop, cid, requirement):
        """A requirement added to a build in progress (not a failure: the attempts are not used up): the builder edits
        on top of its committed attempt, and the suites run again on the new commit."""
        vals, _n, _i = loop.state(cid)
        bs = self._load(cid)
        if bs and bs.get('stage') == 'failed' and bs.get('defect_resume'):
            bs.update(attempt=1, errors=[], restarts={})       # the tools failed, not the change: a fresh start
        elif not bs or bs.get('stage') in ('registered', 'failed', 'new'):
            raise ValueError(f'{cid}: no build in progress to revise (stage {(bs or {}).get("stage")})')
        self._release(bs, 'revised')
        bs.setdefault('revisions', []).append({'at': self.clock(), 'requirement': requirement})
        bs['history'].append({'at': self.clock(), 'event': f'revision: {requirement[:300]}'})
        bs['stage'] = 'session'
        self._save(cid, bs)
        return self._ask(loop, cid, vals, bs, failure=None, revision=requirement)

    def known(self, base):
        """The base commit's known failures: ours, else the deploy agent's list for C (read only), else None."""
        for p in (known_dir() / f'{base}.txt', Path('/mnt/work/deploy_agent/known_failures') /
                  f'{base}.213.136.71.64.txt'):
            if p.exists():
                return {ln.strip() for ln in p.read_text().splitlines() if ln.strip() and not ln.startswith('#')}
        return None

    def _testing(self, loop, cid, vals, bs):
        st = {k: self.c.suite_state(n) for k, n in bs['suites'].items()}
        if any(s['state'] == 'running' for s in st.values()):
            return None
        if 'base' in st and self.known(bs['base']) is None:
            s = st['base']
            if s['state'] != 'done' or s['rc'] not in (0, 1):      # C, not the change: once more, then give up
                n = bs.setdefault('restarts', {}).get('base', 0)
                if n >= 1:
                    return self._fail(loop, cid, bs, f'the base suite of {bs["base"][:10]} did not finish on C twice: {s}',
                                      defect=True)
                bs['restarts']['base'] = n + 1
                self.c.start_suite(bs['suites']['base'], bs['base'])
                self._save(cid, bs)            # the reservation stays held for the re-run
                return {'act': 'build-suite-restart', 'cycle': cid, 'suite': bs['suites']['base'], 'why': str(s)[:200]}
            total, fails, _m = junit_fails(self.c.junit(bs['suites']['base']))
            known_dir().mkdir(parents=True, exist_ok=True)
            (known_dir() / f'{bs["base"]}.txt').write_text(
                f'# known failures of {bs["base"]} on C: {len(fails)} of {total} (policy build {cid})\n'
                + ''.join(k + '\n' for k in sorted(fails)))
        self._release(bs, 'suites finished')
        s = st['built']
        if s['state'] != 'done' or s['rc'] not in (0, 1):
            return self._retry(loop, cid, vals, bs, f'the suite at the built commit did not finish (a hang or a '
                                                    f'collection error?): {s}')
        xml = self.c.junit(bs['suites']['built'])
        total, fails, msgs = junit_fails(xml)
        new = sorted(fails - (self.known(bs['base']) or set()))
        if new:
            detail = '\n'.join(f'{k}: {msgs.get(k, "")[-600:]}' for k in new[:6])
            return self._retry(loop, cid, vals, bs, f'{len(new)} new test failure(s) on C:\n{detail}')
        own = [_module_of(t) for t in (bs['answer'].get('tests') or ())]
        if not ran_all(xml, own):
            return self._retry(loop, cid, vals, bs, f'the builder\'s tests {own} did not run in the suite')
        short = bs['commit'][:7]
        tree = self.c.make_tree(bs['commit'], short, bs['suites']['built'])
        marker = bs['answer'].get('marker')
        loop.built(cid, short, tree, dict(bs['answer']['switches']), marker=marker)
        bs.update(stage='registered', tree=tree, suite={'total': total, 'fails': len(fails), 'new': 0})
        rb = bs.pop('rebasing', None)
        if rb:
            bs.setdefault('rebases', []).append(dict(rb, to=bs['commit'], done=self.clock()))
        bs['history'].append({'at': self.clock(), 'event': f'registered {short} ({total} tests, no new failure)'
                              + (f' -- rebased from {str(rb.get("from"))[:10]} onto the live {str(rb.get("onto"))[:10]}'
                                 if rb else '')})
        self._save(cid, bs)
        from .autonomy import journal
        return journal({'act': 'build-registered', 'cycle': cid, 'commit': bs['commit'], 'tree': tree,
                        'switches': bs['answer']['switches'], 'marker': marker, 'tests': total})

    def _registered(self, loop, cid, vals, bs):
        return None

    # ---- REBASE: a registered build follows the live tree (Boris 2026-12-03 "yes") --------------------------------
    def refresh(self, loop, cid, vals):
        """A registered build whose commit is no longer a fast-forward of the live tree (the live tree moved: another
        trial's code, a fix) is rebased onto the live HEAD and tested again on C -- its suite and, when unknown, the
        live base's -- then registered again with the new commit, so the loader's fast-forward holds when the cycle is
        promoted. A rebase that conflicts goes back to the builder session, the old commit as the reference. A cycle
        that is closed or promoted (its bundle written) is never touched, nor one whose C run has no result yet.
        -> an act, or None."""
        if vals.get('closed') or vals.get('promotion'):
            return None
        cand = (vals.get('c_plan') or {}).get('candidate') or {}
        if not cand.get('code') or not cand.get('built_commit'):
            return None
        bs = self._load(cid)
        if not bs:
            return None
        try:
            if bs.get('rebasing'):                    # a rebase in progress: its stages, as a build's
                if bs.get('stage') in ('registered', 'failed'):
                    return None
                return getattr(self, '_' + bs['stage'])(loop, cid, vals, bs)
            if bs.get('stage') != 'registered' or not bs.get('commit') or not bs.get('worktree'):
                return None
            if not vals.get('c_result'):
                return None                           # its C run is not done: its tree never changes under it
            rc, live, err = _git('rev-parse', 'HEAD')
            if rc != 0:
                raise RuntimeError(f'live HEAD: {err[:200]}')
            if _git('merge-base', '--is-ancestor', live, bs['commit'])[0] == 0:
                return None                           # a fast-forward of the live tree: nothing to do
            return self._rebase(loop, cid, vals, bs, live)
        except Exception as e:  # noqa: BLE001 -- a transient error (ssh, git) is retried on the next tick
            bs.setdefault('errors', []).append({'at': self.clock(), 'stage': 'rebase',
                                                'why': f'{type(e).__name__}: {str(e)[:300]}'})
            self._save(cid, bs)
            return {'act': 'build-error', 'cycle': cid, 'stage': 'rebase', 'why': f'{type(e).__name__}: {e}'}

    def _rebase(self, loop, cid, vals, bs, live):
        from .autonomy import journal
        wt, old, old_base = bs['worktree'], bs['commit'], bs['base']
        _git('reset', '-q', '--hard', 'HEAD', cwd=wt)
        _git('clean', '-fdq', cwd=wt)
        rc, _o, err = _git(*GIT_ID, 'rebase', '-q', '--onto', live, old_base, cwd=wt)
        bs['rebasing'] = {'from': old, 'from_base': old_base, 'onto': live, 'at': self.clock()}
        bs['base'] = live
        if rc != 0:                                   # it conflicts: the builder re-applies the change on the live tree
            _git('rebase', '--abort', cwd=wt)
            _git('reset', '-q', '--hard', live, cwd=wt)
            bs['rebasing']['how'] = 'session'
            bs.update(attempt=1, errors=[])
            bs['history'].append({'at': self.clock(), 'event': f'rebase of {old[:10]} onto the live {live[:10]} '
                                                               f'conflicts: the builder re-applies it'})
            self._save(cid, bs)
            return self._ask(loop, cid, vals, bs, failure=None, revision=(
                f'REBASE: the live tree moved to {live}, and your change {old} (see `git show {old}`) does not apply to '
                f'it cleanly ({err.strip()[:300]}). Re-apply the SAME change on this tree -- the same settings, '
                f'marker and tests -- adapting it only where the live code changed.'))
        _rc, new, _e = _git('rev-parse', 'HEAD', cwd=wt)
        bs['rebasing']['how'] = 'rebase'
        bs.update(stage='queued', commit=new, errors=[])
        bs['suites'] = {'built': f'XPOLT_{cid}_{new[:8]}'}
        if self.known(live) is None:
            bs['suites']['base'] = f'XPOLT_base_{live[:12]}'
        bs['history'].append({'at': self.clock(), 'event': f'rebased {old[:10]} onto the live {live[:10]} -> '
                                                           f'{new[:10]}; tested again on C'})
        self._save(cid, bs)
        journal({'act': 'build-rebase', 'cycle': cid, 'from': old, 'onto': live, 'commit': new})
        return self._queued(loop, cid, vals, bs)

    def _failed(self, loop, cid, vals, bs):
        return None

    def _retry(self, loop, cid, vals, bs, why):
        bs['history'].append({'at': self.clock(), 'event': f'attempt {bs["attempt"]} failed: {why[:500]}'})
        if bs.get('worktree'):                        # uncommitted edits go; a committed attempt stays for the fix
            _git('reset', '-q', '--hard', 'HEAD', cwd=bs['worktree'])
            _git('clean', '-fdq', cwd=bs['worktree'])
        if bs['attempt'] >= MAX_ATTEMPTS:
            return self._fail(loop, cid, bs, why)
        bs['attempt'] += 1
        bs['stage'] = 'session'
        self._save(cid, bs)
        return self._ask(loop, cid, vals, bs, failure=why[:4000])

    def _fail(self, loop, cid, bs, why, defect=False):
        """The build ends. defect: the tools failed (C, git, a step's own error), not the change -- the cycle closes as
        an instrument DEFECT (no verdict on the idea) and a build revision can resume it."""
        self._release(bs, 'build failed')
        bs['stage'] = 'failed'
        bs['defect'] = bool(defect)
        self._save(cid, bs)
        if defect:
            loop.close_defect(cid, f'the build tools failed, not the change: {why[:400]}')
        else:
            loop.fail(cid, f'BUILD: the change could not be built in {bs["attempt"]} attempt(s): {why[:400]}')
        from .autonomy import journal
        return journal({'act': 'build-failed', 'cycle': cid, 'why': why[:500]})


CONTRACT = """\
1. Implement the proposal's code change in your working directory (a scratch git worktree of the live miner repository
   at the live commit). Edit only files under scripts/ and tests/; delete nothing; touch nothing outside the worktree.
2. EVERY behaviour change sits behind MINOS_V2_* settings read from the process environment the way the surrounding
   code reads its settings (e.g. the module's _num / _flag helpers over `env`). DEFAULT OFF: with the settings unset the
   miner must make exactly the decisions it makes today -- same configs, same order, same random draws.
3. When the mechanism acts, write ONE log line through the module's existing logger/print path, and give its exact text
   as "marker" (variable parts as {placeholders}, e.g. "[restart-carry] seeded {n} configs from {k} areas"): the C smoke
   run checks that it fired.
4. Add a test file tests/test_policy_<short_name>.py: the settings unset change nothing; set, the mechanism acts as the
   proposal says. Keep it fast (no GATK, no network, < 10 s).
5. You have no shell and cannot run tests: code commits your edits and runs the FULL test suite on server C; a new
   failure comes back to you once with its message. Read the code you change and its tests before editing.
6. FINAL MESSAGE: ONE JSON object, no prose after it:
   {"switches": {"MINOS_V2_...": "<the value that switches it ON>"}, "marker": "...",
    "files": ["scripts/...", "tests/..."], "tests": ["tests/test_policy_....py"], "summary": "<one line>"}
"""
