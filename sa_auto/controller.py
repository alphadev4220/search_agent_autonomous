"""The durable controller. Each tick: for every non-terminal experiment, take its lease and run ONE step of its state.

Every step is safe to re-run after a crash at any point:
  * transitions carry idempotency keys (a repeated step or completion event applies nothing twice);
  * the remote execution id is persisted BEFORE launch, and the launch attempt is counted before it is made, so a lost
    acknowledgement or a restart is reconciled with adapter.lookup(id) before any retry;
  * artifacts are recorded with their sha256 and never change; evidence is written once; ledger rows carry keys;
  * a child experiment (CONTINUE / CONFIRM) has a deterministic id, so a re-run cannot create two.
A finished C run is noticed by the controller's own RUNNING step and goes straight to fetch + validation in the same
tick -- nothing waits for a later production-round session to remember it.
"""
import hashlib
import json
import socket
import os
import time

from . import config as C
from . import evidence as EV
from . import review as RV
from .adapters import AdapterRefused, LaunchUncertain
from .lifecycle import TERMINAL
from .store import IllegalTransition


class SimulatedCrash(RuntimeError):
    """Raised at a named crash point (tests): the controller process 'dies' there."""


def plan_hash(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()


PLAN_REQUIRED = ('round_key', 'adapter', 'resources', 'criteria', 'reject_conditions', 'expected', 'role')


def validate_plan(plan):
    miss = [k for k in PLAN_REQUIRED if k not in plan]
    if miss:
        return f'plan lacks {miss}'
    if not isinstance(plan['resources'], dict) or 'hours' not in plan['resources']:
        return 'plan.resources needs hours (and evals / cpu_threads / ram_gb where known)'
    if plan.get('mode') not in ('DISCOVERY', 'CONFIRMATION', 'REPLAY', 'CALIBRATION'):
        return 'plan.mode must be DISCOVERY, CONFIRMATION, REPLAY or CALIBRATION'
    if plan.get('mode') == 'CALIBRATION' and (plan.get('kind') != 'calibration' or not plan.get('calibration')):
        return 'a CALIBRATION plan needs kind calibration and its calibration block (calibration.build)'
    if plan.get('kind') == 'coverage' and (plan.get('mode') != 'DISCOVERY' or not plan.get('areas')):
        return 'a coverage plan is DISCOVERY with its areas (coverage.build_plan)'
    if plan.get('kind') == 'replay_pair':
        if plan.get('mode') != 'CONFIRMATION' or not plan.get('calibration') or not plan.get('replay'):
            return 'a replay_pair plan is CONFIRMATION with its calibration (live variant) and replay blocks'
    return None


class Controller:
    def __init__(self, store, governor, adapters, sessions=None, owner=None, crash_points=None, targets_of=None,
                 scorer_path=None, clock=time.time):
        self.store, self.gov, self.adapters = store, governor, adapters
        self.sessions = sessions or RV.Sessions(backend='rules', governor=governor)
        if getattr(self.sessions, 'gov', None) is None:
            self.sessions.gov = governor                   # the model budget is the governor's
        self.owner = owner or f'{socket.gethostname()}:{os.getpid()}:{id(self)}'
        self.crash_points = set(crash_points or ())
        from .intake import targets_from_plan
        self.targets_of = targets_of or targets_from_plan
        self.scorer_path = scorer_path
        self.clock = clock
        self.log = []

    def _crash(self, point):
        if point in self.crash_points:
            self.crash_points.discard(point)
            raise SimulatedCrash(point)

    def _say(self, exp_id, msg):
        self.log.append(f'{exp_id}: {msg}')

    # ---- submission -----------------------------------------------------------------------------------------------
    def submit(self, hypothesis, plan=None, mode='DISCOVERY', kind='offline', role=None, extra=None, exp_id=None,
               parent_exp=None):
        rec = dict(extra or {}, hypothesis=hypothesis, mode=mode, kind=kind, role=role or (plan or {}).get('role'),
                   parent_exp=parent_exp)
        if plan is not None:
            plan = dict(plan, mode=plan.get('mode', mode))
            err = validate_plan(plan)
            if err:
                raise ValueError(err)
            rec['plan'] = plan
        return self.store.create_experiment(rec, state='PLANNED' if plan is not None else 'QUESTION', exp_id=exp_id)

    # ---- the loop -------------------------------------------------------------------------------------------------
    def tick(self):
        acted = []
        for ev in self.store.pending_events():
            self.store.mark_event(ev['id'])               # events are an audit trail; transitions carry the effects
        # a decision whose follow-up was not created yet (a restart between the decision and the spawn)
        for exp in self.store.list_experiments(states=['CONTINUE', 'CONFIRM']):
            nxt = exp['rec'].get('next_action') or {}
            if nxt.get('action') == 'spawn' and not self.store.get(nxt['child']):
                self._apply_next(exp['id'])
                acted.append((exp['id'], 'spawned follow-up'))
        for exp in self.store.list_experiments(active_only=True):
            name = f'exp:{exp["id"]}'
            if not self.store.claim(name, self.owner):
                continue
            try:
                for _ in range(8):                         # follow a chain of immediate steps in one tick
                    exp = self.store.get(exp['id'])
                    if exp['state'] in TERMINAL:
                        break
                    a = self.step(exp)
                    if not a:
                        break
                    acted.append((exp['id'], a))
            finally:
                self.store.release(name, self.owner)
        return acted

    def run_until_quiet(self, max_ticks=50, sleep=0.0):
        for _ in range(max_ticks):
            if not self.tick():
                return
            if sleep:
                time.sleep(sleep)

    def step(self, exp):
        h = getattr(self, f'_on_{exp["state"].lower()}', None)
        return h(exp) if h else None

    # ---- QUESTION -> PLANNED --------------------------------------------------------------------------------------
    def _on_question(self, exp):
        if exp['rec'].get('plan'):
            return self._to(exp, 'PLANNED', 'plan present')
        # a follow-up is EXPERIMENT INTERPRETATION (its parent's evidence -> the next plan); a new question is SEARCH
        kind = 'interpret' if exp['rec'].get('parent_exp') else 'reason'
        st = self.sessions.request(kind, exp['id'], {'question': exp['rec']['hypothesis'],
                                                     'context': exp['rec'].get('context')})
        plan = self.sessions.collect(kind, exp['id'])
        if not plan:
            if st.get('state') in ('refused', 'pending') and exp['rec'].get('waiting') != st.get('why'):
                self.store.update_rec(exp['id'], {'waiting': st.get('why')})
            return None
        sess = plan.pop('_session', None)
        err = validate_plan(plan)
        req = exp['rec'].get('required_mode')
        if not err and req and plan.get('mode') != req:
            err = f'this follow-up must be a {req} experiment, the plan says {plan.get("mode")}'
        if not err and req == 'CONFIRMATION' and plan.get('round_key') in (exp['rec'].get('context') or {}).get(
                'exclude_rounds', []):
            err = 'a confirmation must use rounds the discovery did not see'
        if not err and exp['rec'].get('follow_ups_left') is not None:
            plan = dict(plan, follow_ups_left=exp['rec']['follow_ups_left'])     # the bound is code's, not the plan's
        if err:
            if exp['rec'].get('plan_rejected') != err:
                self.store.update_rec(exp['id'], {'plan_rejected': err})
            return None
        if sess is not None:
            plan = dict(plan, author=f'{kind}-session:{sess.get("session_id")}')   # the author IS that session
        sessions = dict(exp['rec'].get('sessions') or {})
        sessions[kind] = sess
        self.store.update_rec(exp['id'], {'plan': plan, 'sessions': sessions, 'waiting': None})
        return self._to(exp, 'PLANNED', f'{kind} plan validated'
                        + (' (planned on a FALLBACK model: a different condition)' if (sess or {}).get('fallback') else ''))

    # ---- PLANNED -> WAIT_RESOURCE: freeze the plan and pin identities ---------------------------------------------
    def _on_planned(self, exp):
        rec = exp['rec']
        plan = rec['plan']
        ad = self.adapters[plan['adapter']]
        if not rec.get('plan_frozen'):
            ids = dict(ad.identities(plan))
            from . import scoring
            ids['scorer_sha256'] = scoring.scorer(self.scorer_path)[1]
            for k in ('round_key', 'rule_id', 'rule_version', 'generator_hash', 'bundle_id', 'recovery_id', 'input_sha'):
                if plan.get(k) is not None:
                    ids[k] = plan[k]
            self.store.update_rec(exp['id'], {'plan_hash': plan_hash(plan), 'identities': ids,
                                              'limits': plan['resources'], 'expected': plan['expected'],
                                              'reject_conditions': plan['reject_conditions'], 'plan_frozen': True})
        return self._to(exp, 'WAIT_RESOURCE', 'plan frozen')

    # ---- WAIT_RESOURCE -> RESERVED ----------------------------------------------------------------------------------
    def _on_wait_resource(self, exp):
        ad = self.adapters[exp['rec']['plan']['adapter']]
        rid, why = self.gov.try_reserve(exp, ad)
        if not rid:
            if exp['rec'].get('waiting') != why:
                self.store.update_rec(exp['id'], {'waiting': why})
            return None
        return self._to(exp, 'RESERVED', why, patch={'reservation': rid, 'waiting': None})

    # ---- RESERVED -> RUNNING: stable id first, reconcile before every retry ----------------------------------------
    def _on_reserved(self, exp):
        rec = exp['rec']
        plan = dict(rec['plan'], exp_id=exp['id'])
        ad = self.adapters[plan['adapter']]
        rid = rec.get('remote_id')
        if not rid:
            from .adapters.ctest import remote_name
            rid = remote_name(exp['id'])
            self.store.update_rec(exp['id'], {'remote_id': rid})
            self._crash('after_remote_id')
        found = ad.lookup(rid)
        if found:
            return self._to(exp, 'RUNNING', f'reconciled: {rid} exists ({found.get("state")})',
                            patch={'launched_at': rec.get('launched_at') or self.clock()})
        n = int(rec.get('launch_attempts') or 0)
        if n >= C.MAX_LAUNCH_ATTEMPTS:
            return self._fail(exp, f'{n} launch attempts and {rid} never appeared')
        self.store.update_rec(exp['id'], {'launch_attempts': n + 1})
        try:
            ad.launch(rid, plan)
        except LaunchUncertain as e:
            self._say(exp['id'], f'launch uncertain ({e}); reconciling {rid} next tick')
            return None
        except AdapterRefused as e:
            return self._fail(exp, f'adapter refused: {e}')
        self._crash('after_launch')
        return self._to(exp, 'RUNNING', f'launched {rid}', patch={'launched_at': self.clock()})

    # ---- RUNNING -> VALIDATING: completion detected here, monitoring and yield -------------------------------------
    def _on_running(self, exp):
        rec = exp['rec']
        ad = self.adapters[rec['plan']['adapter']]
        rid = rec['remote_id']
        st = ad.status(rid)
        if st['state'] == 'running':
            stop = self.gov.observe(exp, st.get('use') or {})
            # our own run's load is never priority work: the adapter discounts the run's own process tree
            y, ywhy = self.gov.yield_requested(ad, own='sa_' + rid)
            strikes = int(rec.get('yield_strikes') or 0) + 1 if y else 0
            if strikes != int(rec.get('yield_strikes') or 0):
                self.store.update_rec(exp['id'], {'yield_strikes': strikes, 'last_yield_check': ywhy})
            if y and strikes >= C.YIELD_STRIKES and rec['plan'].get('preemptible', True) and not rec.get('drained'):
                ad.stop(rid)
                self.store.update_rec(exp['id'], {'drained': f'yielded: {ywhy}'})
            elif stop and not rec.get('stopped_for'):
                ad.stop(rid)
                self.store.update_rec(exp['id'], {'stopped_for': stop})
            return None
        if rec.get('drained'):
            return self._requeue_drained(exp, ad, rid, st)
        if st['state'] == 'missing':
            if ad.lookup(rid):
                return None
            return self._fail(exp, f'{rid} vanished while running')
        self.store.put_event('completed' if st['state'] == 'finished' else 'run_failed', exp['id'],
                             {'remote_id': rid, 'detail': st.get('detail')}, idem=f'{rid}:{st["state"]}')
        self._crash('after_completion_event')
        return self._to(exp, 'VALIDATING', f'run {st["state"]}', patch={'run_state': st['state'],
                                                                        'use_at_end': st.get('use')})

    def _requeue_drained(self, exp, ad, rid, st):
        """A run we stopped for priority work is TRUNCATED: its best-found numbers are a lower bound, so it is never
        validated or judged. Its partial artifacts are kept (named by run), the reservation is released (charging the
        hours held), and the same frozen plan goes back to WAIT_RESOURCE under a fresh remote name."""
        rec = exp['rec']
        n = int(rec.get('attempt') or 1)
        dest = C.EXPERIMENTS / exp['id'] / 'attempts' / rid
        try:
            files = ad.fetch(rid, dest)
            from .scoring import sha256_file
            for name, path in sorted(files.items()):
                self.store.add_artifact(exp['id'], f'{rid}/{name}', sha256_file(path), os.path.getsize(path), path)
        except Exception as e:                                           # noqa: BLE001 -- partial artifacts are a record
            files = {'fetch_error': f'{type(e).__name__}: {e}'}
        hist = list(rec.get('drain_history') or []) + [{'remote_id': rid, 'why': rec['drained'], 'end_state': st['state'],
                                                       'use': st.get('use'), 'artifacts': sorted(files)}]
        self.gov.release(exp['id'], f'drained: {rec["drained"]}')
        if n >= C.MAX_DRAINS:
            return self._fail(exp, f'drained {n} times for priority work; last: {rec["drained"]}')
        from .adapters.ctest import remote_name
        nxt = f'{remote_name(exp["id"])}r{n + 1}'
        return self._to(exp, 'WAIT_RESOURCE', f'{rid} drained ({rec["drained"]}); requeued as {nxt}',
                        idem=f'{exp["id"]}:WAIT_RESOURCE:a{n + 1}',
                        patch={'attempt': n + 1, 'remote_id': nxt, 'drained': None, 'drain_history': hist,
                               'yield_strikes': 0, 'reservation': None, 'launched_at': None})

    # ---- VALIDATING -> REVIEWING: idempotent fetch, immutable artifacts, validated evidence ------------------------
    def _on_validating(self, exp):
        rec = exp['rec']
        if rec.get('evidence') is None:
            ad = self.adapters[rec['plan']['adapter']]
            dest = C.EXPERIMENTS / exp['id'] / 'artifacts'
            files = ad.fetch(rec['remote_id'], dest)
            self._crash('after_fetch')
            for name, path in sorted(files.items()):
                from .scoring import sha256_file
                self.store.add_artifact(exp['id'], name, sha256_file(path), os.path.getsize(path), path)
            try:
                if rec['plan'].get('kind') == 'calibration':
                    from . import calibration as CAL
                    ev = CAL.validate(files, rec['plan'])
                elif rec['plan'].get('kind') == 'replay_pair':
                    from . import replay as RP
                    ev = RP.validate_pair(files, rec['plan'], scorer_path=self.scorer_path)
                elif rec['plan'].get('kind') == 'coverage':
                    from . import coverage as CV
                    ev = CV.validate(files, rec['plan'], scorer_path=self.scorer_path)
                elif rec['plan'].get('kind') == 'field_match':
                    from . import fieldmatch as FM
                    ev = FM.validate(files, rec['plan'], scorer_path=self.scorer_path)
                else:
                    ev = EV.validate_c_result(files, self.targets_of(exp), scorer_path=self.scorer_path,
                                              mode=rec['plan'].get('mode', 'DISCOVERY'),
                                              objective=rec['plan'].get('objective_spec'))
            except EV.MissingArtifacts as e:
                n = int(rec.get('fetch_attempts') or 0) + 1
                self.store.update_rec(exp['id'], {'fetch_attempts': n, 'last_fetch_problem': str(e)})
                if n >= C.MAX_FETCH_ATTEMPTS:
                    return self._fail(exp, f'artifacts still missing after {n} fetches: {e.missing}')
                wait = C.RETRY_BACKOFF_S[min(n - 1, len(C.RETRY_BACKOFF_S) - 1)]
                return self._to(exp, 'RETRY_WAIT', f'missing {e.missing}; retry in {wait}s',
                                idem=f'{exp["id"]}:RETRY_WAIT:fetch{n}', patch={'retry_at': self.clock() + wait})
            except EV.InvalidEvidence as e:
                return self._fail(exp, f'evidence invalid: {e}')
            ev['identities'] = rec.get('identities')
            if rec.get('stopped_for') or rec.get('drained'):
                ev['ended_early'] = rec.get('stopped_for') or rec.get('drained')
            self.store.update_rec(exp['id'], {'evidence': ev})
            self._crash('after_evidence')
        ev = self.store.get(exp['id'])['rec']['evidence']
        pool = self.adapters[rec['plan']['adapter']].pool
        c = ev.get('costs') or {}
        for res, amt in (('engine_s_scored', c.get('engine_s_scored', 0)), ('engine_s_failed', c.get('engine_s_failed', 0)),
                         ('wall_s_all', c.get('wall_s_all', 0)), ('evaluations', c.get('evaluations', 0))):
            self.store.charge(exp['id'], pool, res, amt or 0, idem=f'{exp["id"]}:{res}')
        self.gov.release(exp['id'], 'run ended, evidence validated')
        self._crash('after_release')
        return self._to(exp, 'REVIEWING', 'evidence validated')

    # ---- REVIEWING -> decision -------------------------------------------------------------------------------------
    def _on_reviewing(self, exp):
        rec = exp['rec']
        plan, ev = rec['plan'], rec['evidence']
        # THE FROZEN PROTOCOL AND THE RAW EVIDENCE: the reviewer reads the artifacts themselves (path + sha256), not
        # only code's summary, in its own session
        packet = {'exp_id': exp['id'], 'hypothesis': rec['hypothesis'], 'plan': plan, 'plan_hash': rec.get('plan_hash'),
                  'protocol': {'plan_hash': rec.get('plan_hash'), 'criteria': plan.get('criteria'),
                               'reject_conditions': rec.get('reject_conditions'), 'expected': rec.get('expected'),
                               'limits': rec.get('limits'), 'frozen': bool(rec.get('plan_frozen'))},
                  'raw_evidence': [{'name': a['name'], 'path': a['path'], 'sha256': a['sha256'], 'bytes': a['bytes']}
                                   for a in self.store.artifacts(exp['id'])],
                  'evidence': ev, 'identities': rec.get('identities'),
                  'plan_sessions': rec.get('sessions')}
        st = self.sessions.request('review', exp['id'], packet, author=plan.get('author', 'reasoner'))
        verdict = self.sessions.collect('review', exp['id'])
        if not verdict:
            if st.get('state') in ('refused', 'pending') and rec.get('waiting') != st.get('why'):
                self.store.update_rec(exp['id'], {'waiting': st.get('why')})
            return None
        sess = verdict.get('_session') or {}
        if verdict.get('reviewer') and verdict.get('reviewer') == plan.get('author'):
            return self._fail(exp, 'the reviewer is the plan\'s author: a change cannot approve itself')
        plan_sids = {(s or {}).get('session_id') for s in (rec.get('sessions') or {}).values()}
        if sess.get('session_id') and sess.get('session_id') in plan_sids:
            return self._fail(exp, 'the review ran in the planning session: reviews need a separate session')
        dec, why = RV.decide(plan, ev, verdict)
        if dec is None:
            return None
        nxt = self._next_action(exp, dec)
        sessions = dict(rec.get('sessions') or {})
        sessions['review'] = sess
        cond = {k: {'requested': (s or {}).get('requested_model'), 'effort': (s or {}).get('requested_effort'),
                    'actual': (s or {}).get('actual_models'), 'fallback': bool((s or {}).get('fallback'))}
                for k, s in sessions.items() if s}
        self._crash('before_decision')
        ok = self._to(exp, dec, why, patch={'review': {k: v for k, v in verdict.items() if k != '_session'},
                                            'decision': dec, 'decision_reason': why, 'next_action': nxt,
                                            'sessions': sessions, 'model_condition': cond, 'waiting': None})
        self._crash('after_decision')
        if plan.get('kind') == 'replay_pair':
            from . import replay as RP
            RP.record(exp['id'], plan, ev, dec, path=plan.get('replay', {}).get('records_path'))
        self._apply_next(exp['id'])
        return ok

    def _next_action(self, exp, dec):
        plan = exp['rec']['plan']
        if plan.get('kind') == 'field_match':
            return {'action': 'record_field_match', 'why': f'{dec}: '
                    + ('a config reproduces the winner\'s call set: seed material for this round type'
                       if dec in ('ACCEPT', 'CONFIRM') else 'no exact match at this density' if dec == 'REJECT'
                       else 'inconclusive')}
        if plan.get('kind') == 'coverage':
            return {'action': 'record_coverage', 'why': f'{dec}: '
                    + ('a config inside our own areas reached the winner' if dec in ('ACCEPT', 'CONFIRM') else
                       'nothing inside our own areas reached the winner' if dec == 'REJECT' else 'inconclusive')}
        if plan.get('kind') == 'replay_pair':
            # a pair is one measurement: its outcome goes to the agent's replay record; the next pair is chosen by
            # the replay queue (replay.next_plan), never spawned from this one
            return {'action': 'record_replay', 'why': f'{dec}: booked on the rule\'s replay record'}
        if plan.get('kind') == 'calibration':
            if dec == 'ACCEPT':
                return {'action': 'record_calibration',
                        'why': 'the live-only instrument reproduces our live score on this round: confirmations may '
                               'use it'}
            return {'action': 'stop', 'why': 'NOT reproduced: no confirmation may be read on this round until the '
                                             'live-only setup is fixed'}
        if dec == 'CONFIRM':
            return {'action': 'spawn', 'mode': 'CONFIRMATION', 'child': f'{exp["id"]}_confirm',
                    'why': 'a positive non-confirmation result: confirm with live-only decisions on unseen rounds'}
        if dec == 'CONTINUE':
            if int(plan.get('follow_ups_left', 1)) <= 0:
                return {'action': 'stop', 'why': 'inconclusive and the hypothesis has no follow-up budget left'}
            return {'action': 'spawn', 'mode': plan.get('mode'), 'child': f'{exp["id"]}_cont',
                    'why': 'inconclusive: one bounded follow-up of the same hypothesis'}
        if dec == 'ACCEPT':
            return {'action': 'record_validated_gain', 'why': 'confirmed under the declared comparison'}
        return {'action': 'stop', 'why': 'rejected by the predeclared criteria or the reviewer'}

    def _apply_next(self, exp_id):
        exp = self.store.get(exp_id)
        nxt = exp['rec'].get('next_action') or {}
        if nxt.get('action') != 'spawn' or self.store.get(nxt['child']):
            return
        # The follow-up starts as a QUESTION for the reasoner, with the parent's evidence: a confirmation needs UNSEEN
        # rounds and the live-only adapter, a continuation needs a bounded new batch -- both are choices, not re-runs.
        # Code holds the bound (follow_ups_left) and the required mode.
        pplan = exp['rec']['plan']
        left = None if nxt['mode'] == 'CONFIRMATION' else int(pplan.get('follow_ups_left', 1)) - 1
        ctx = {'parent': exp_id, 'parent_plan_hash': exp['rec'].get('plan_hash'),
               'parent_evidence': {k: (exp['rec'].get('evidence') or {}).get(k) for k in
                                   ('best', 'baseline', 'best_minus_baseline', 'scored', 'failed', 'mode', 'costs')},
               'parent_decision': exp['rec'].get('decision'), 'why': nxt['why'],
               'exclude_rounds': [pplan.get('round_key')] if nxt['mode'] == 'CONFIRMATION' else []}
        try:
            self.store.create_experiment({'hypothesis': exp['rec']['hypothesis'], 'mode': nxt['mode'],
                                          'kind': exp['rec']['kind'], 'role': exp['rec'].get('role'),
                                          'required_mode': nxt['mode'], 'follow_ups_left': left, 'context': ctx,
                                          'parent_exp': exp_id, 'family_id': exp['rec'].get('family_id')},
                                         state='QUESTION', exp_id=nxt['child'])
        except Exception as e:                                          # noqa: BLE001
            if 'UNIQUE' not in str(e):
                raise

    # ---- side states ----------------------------------------------------------------------------------------------
    def _on_retry_wait(self, exp):
        if self.clock() < float(exp['rec'].get('retry_at') or 0):
            return None
        return self._to(exp, exp['resume_to'], 'retry time reached',
                        idem=f'{exp["id"]}:resume:{exp["rec"].get("retry_at")}')

    def _on_paused(self, exp):
        return None

    def pause(self, exp_id, why, actor='human'):
        return self.store.transition(exp_id, 'PAUSED', actor, why, idem=f'{exp_id}:PAUSED:{time.time()}')

    def resume(self, exp_id, actor='human'):
        exp = self.store.get(exp_id)
        return self.store.transition(exp_id, exp['resume_to'], actor, 'resumed', idem=f'{exp_id}:resume:{time.time()}')

    def cancel(self, exp_id, why, actor='human'):
        exp = self.store.get(exp_id)
        rid = exp['rec'].get('remote_id')
        if rid and exp['state'] in ('RUNNING', 'RESERVED'):
            try:
                self.adapters[exp['rec']['plan']['adapter']].stop(rid)
            except Exception:                                           # noqa: BLE001
                pass
        self.gov.release(exp_id, f'cancelled: {why}')
        return self.store.transition(exp_id, 'CANCELLED', actor, why, idem=f'{exp_id}:CANCELLED')

    # ---- helpers --------------------------------------------------------------------------------------------------
    def _to(self, exp, to, why, idem=None, patch=None):
        n = int((exp.get('rec') or {}).get('attempt') or 1)               # a requeued run repeats the forward states
        try:
            done = self.store.transition(exp['id'], to, 'controller', why,
                                         idem=idem or (f'{exp["id"]}:{to}' if n == 1 else f'{exp["id"]}:{to}:a{n}'),
                                         patch=patch)
        except IllegalTransition:
            return None
        self._say(exp['id'], f'{exp["state"]} -> {to}: {why}')
        return f'{exp["state"]}->{to}' if done else None

    def _fail(self, exp, why):
        self.gov.release(exp['id'], f'failed: {why}')
        return self._to(exp, 'FAILED', why, patch={'failure': why})
