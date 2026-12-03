"""THE POLICY GRAPH (LangGraph): one durable thread per cycle, resumed by every tick until it closes.

  capture -> diagnose -> propose -> run_c -> review -> approve (INTERRUPT) -> promote -> observe -> close

* Every node either finishes its step (writes its field) or says why it waits (`wait`); the router at START sends a
  resumed cycle to the first unfinished step, so a tick after a crash, a restart or a long C run continues where the
  cycle stood. The state is checkpointed in SQLite (policy/graph.db); thread id = the cycle id.
* STABLE IDS: cycle PC_<round key>; proposal PP_<sha of the cycle and the change>; C experiment XPOL_<proposal hash>;
  promotion bundle PB_<proposal hash>. A resumed graph reconciles work already launched by these ids, never twice.
* MODEL STEPS (diagnose, propose, policy_review) are separate sa_auto sessions on the model policy's model, started under
  the governor's model budget; code validates every answer. CODE STEPS (capture, run_c, promote, observe, close) do
  generation, scoring, budgets and dispatch.
* APPROVAL: only an ADVANCE review reaches `approve`, which interrupts the graph until it is resumed with
  {'approved': bool, 'by': <who>, 'ref': <their words>} -- by an operator, or by the AUTONOMY (autonomy.py, Boris
  2026-12-03 "I want the langgraph agent do everything without me": reviewer and code both ADVANCE, one live trial at a
  time). Promotion writes a bundle and its loader; the autonomy (or an operator) arms it for a round, and the loader
  restarts the miner once, after that round's submission, with MINOS_ALLOW_RESUBMIT=0.
* Failed ideas are written to policy/ledger.jsonl and shown to every later diagnosis and proposal, so the loop moves on.
"""
import hashlib
import json
import operator
import sqlite3
import time
from typing import Annotated, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .. import config as C
from . import capture as CP

#: BORIS'S DESIGN (2026-12-03): each round's BAM has many peaks; the solver must PROPOSE distinct peaks early, PICK the
#: one that goes highest from a few evaluations, CLIMB it fast -- a cycle names the job that failed and changes the
#: search CODE for it (the roles before 12-03 stay readable in old cycles)
ROLES = ('propose_peaks', 'pick_peak', 'climb_peak')
OLD_ROLES = ('opening_selection', 'area_refinement', 'restart_seeding')
#: WHEN A MECHANISM ACTS (Boris 2026-12-02 "yes" to routing by it): C is ~4% of the fleet, so only what acts in the round's
#: first minutes is screened by a scaled comparison on C; a mid / late mechanism gets a short SMOKE run there (does its
#: code path run and fire, error-free) and the full-fleet trial decides
PHASES = ('opening', 'early', 'mid', 'late')
SCREEN_PHASES = ()            # Boris 2026-12-03: C tests only that a change runs (a smoke run); the live rounds judge it
CODE_ONLY = True              # Boris 2026-12-03: "we need real updates in our solver itself, not settings"
SMOKE_WALL_MIN = 15.0
SCREEN_MAX_ROUNDS = 3
RECS = ('REJECT', 'MORE_EVIDENCE', 'ADVANCE')            # ordered: a reviewer can lower the code's decision, never raise
GOAL = ('Outright wins on the published score. The measure: our final score minus the best competing miner\'s score '
        '(> 0 a win, 0 a tie, < 0 a loss whose size says how close). Minute 5 is a checkpoint, not the objective.')


def policy_dir():
    return C.ROOT / 'policy'


def ledger_path():
    return policy_dir() / 'ledger.jsonl'


def sha(obj, n=10):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:n]


def ledger(n=40, ideas_only=True):
    """The ledger's last n records; ideas_only: without the cycles an operator closed as an instrument DEFECT (those
    say nothing about an idea)."""
    try:
        rows = [json.loads(l) for l in open(ledger_path()) if l.strip()]
    except (OSError, ValueError):
        return []
    if ideas_only:
        rows = [r for r in rows if r.get('kind') not in ('defect', 'ended')]   # neither judged the idea
    return rows[-n:]


class Cycle(TypedDict, total=False):
    cycle_id: str
    rounds: list                 # the cycle's revealed rounds (round ids), the focus last
    captures: list               # [{'round_key', 'path', 'sha256'}]
    captures_ok: bool
    status: str
    wait: str
    diagnosis: dict
    proposal: dict
    c_plan: dict
    c_result: dict
    trial_protocol: dict         # the trial's machine-readable rounds and rejection conditions (protocol.py)
    review: dict
    approval: dict
    promotion: dict
    observation: dict
    failed: str                  # why a step ended the cycle early (an invalid answer, a failed session or run)
    closed: dict
    log: Annotated[list, operator.add]


class Deps:
    """What the nodes call. Tests inject fakes; the CLI builds the real ones."""

    def __init__(self, sessions, capture=None, brief=None, run_c=None, promote=None, observe=None, limits=None,
                 clock=time.time):
        self.sessions = sessions
        self.capture = capture or CP.capture
        self.brief = brief or CP.brief
        self.run_c = run_c                   # plan -> {'state': 'pending'|'done'|'refused', ...}; None: not built yet
        self.promote = promote               # (cycle state) -> promotion record or {'wait': why}; None: not built yet
        self.observe = observe               # (cycle state) -> observation record; None: not built yet
        self.limits = dict(limits or {})
        self.clock = clock


def _note(msg, clock):
    return [f'{time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock()))} {msg}']


# ---- validation of the model answers ---------------------------------------------------------------------------------
def check_diagnosis(a):
    if not isinstance(a, dict):
        return 'no answer'
    miss = [k for k in ('opportunity', 'decision', 'evidence', 'claim', 'role') if not a.get(k)]
    if miss:
        return f'diagnosis lacks {miss}'
    if a['role'] not in ROLES:
        return f'unknown role {a["role"]!r}'
    if (a.get('claim') or {}).get('status') not in ('UNTESTED_CLAIM', 'OBSERVED_DECISION'):
        return 'the claim is not labelled UNTESTED_CLAIM / OBSERVED_DECISION'
    return None


def check_proposal(a):
    if not isinstance(a, dict):
        return 'no answer'
    miss = [k for k in ('policy_change', 'role', 'mechanism', 'compute_budget', 'reject_if', 'expected') if not a.get(k)]
    if miss:
        return f'proposal lacks {miss}'
    if a['role'] not in ROLES:
        return f'unknown role {a["role"]!r}'
    ch = a['policy_change']
    if ch.get('type') not in ('env', 'code'):
        return 'policy_change.type is not env / code'
    if CODE_ONLY and ch['type'] != 'code':
        return ('a settings-only change: the design asks for a change in how the search works -- search code '
                '(Boris 2026-12-03)')
    if ch['type'] == 'env':
        env = ch.get('env') or {}
        if not env:
            return 'an env change with no settings'
        bad = [k for k in env if not str(k).startswith('MINOS_V2_')]
        if bad:
            return f'env change outside MINOS_V2_*: {bad}'
    if ch['type'] == 'code' and not ch.get('code'):
        return 'a code change with no description'
    if a.get('trial_protocol') is not None:
        from . import protocol as PT
        err = PT.validate(a['trial_protocol'])
        if err:
            return f'trial_protocol: {err}'
    b = a['compute_budget']
    if not isinstance(b.get('rounds'), list) or not b['rounds']:
        return 'compute_budget.rounds is empty'
    return None


def acts_in(proposal, diagnosis):
    """(phase, source): the proposal's own `acts_in.phase`, else from the diagnosed decision's minute (< 10 opening,
    < 15 early, < 35 mid, else late), else 'mid'."""
    a = (proposal or {}).get('acts_in') or {}
    if a.get('phase') in PHASES:
        return a['phase'], 'the proposal'
    try:
        m = float(((diagnosis or {}).get('decision') or {}).get('minute'))
    except (TypeError, ValueError):
        return 'mid', 'no minute given: mid'
    ph = 'opening' if m < 10 else 'early' if m < 15 else 'mid' if m < 35 else 'late'
    return ph, f'the diagnosed decision at minute {m:g}'


# ---- the graph -------------------------------------------------------------------------------------------------------
def route(s):
    if s.get('closed') or s.get('wait'):
        return END
    if s.get('failed'):
        return 'close'
    if not s.get('captures_ok'):
        return 'capture'
    if not s.get('diagnosis'):
        return 'diagnose'
    if not s.get('proposal'):
        return 'propose'
    if not s.get('c_result'):
        return 'run_c'
    if not s.get('review'):
        return 'review'
    if (s['review'].get('decision') or 'REJECT') != 'ADVANCE':
        return 'close'
    if not s.get('approval'):
        return 'approve'
    if not s['approval'].get('approved'):
        return 'close'
    if not s.get('promotion'):
        return 'promote'
    if not (s.get('observation') or {}).get('final'):
        return 'observe'
    return 'close'


DONE_STATUS = {'diagnose': 'diagnosed', 'propose': 'proposed', 'policy_review': 'reviewed', 'protocol': 'protocol'}
NODES = ('capture', 'diagnose', 'propose', 'run_c', 'review', 'approve', 'promote', 'observe', 'close')


def build(deps):
    clock = deps.clock

    def capture(s):
        caps, waiting = [], []
        for rid in s.get('rounds') or ():
            cap, path = deps.capture(rid)
            if not CP.is_final(cap.get('published')):
                waiting.append(f'{rid}: {(cap.get("published") or {}).get("state")}')
            caps.append({'round_key': cap.get('round_key'), 'round_id': rid, 'path': str(path), 'sha256': cap.get('sha256')})
        if waiting:
            return {'wait': 'published scores not in yet: ' + '; '.join(waiting), 'status': 'capture'}
        return {'captures': caps, 'captures_ok': True, 'status': 'captured', 'log': _note(f'captured {len(caps)} round(s)', clock)}

    def _briefs(s):
        out = []
        for c in s.get('captures') or ():
            try:
                cap = json.loads(open(c['path']).read())
            except (OSError, ValueError):
                continue
            out.append({'path': c['path'], 'brief': deps.brief(cap)})
        return out

    def _model(kind, s, packet, check, field):
        cid = s['cycle_id']
        r = deps.sessions.request(kind, cid, packet, author='policy-graph')
        if r.get('state') == 'refused':
            return {'wait': f'{kind} session refused: {r.get("why")}', 'status': kind}
        a = deps.sessions.collect(kind, cid)
        if a is None:
            return {'wait': f'{kind} session {r.get("state")}', 'status': kind}
        if a.get('_failed'):
            return {'failed': f'{kind} session failed: {a.get("_why")}'}
        err = check(a)
        if err:
            return {'failed': f'{kind}: invalid answer ({err})'}
        return {field: a, 'status': DONE_STATUS[kind], 'log': _note(f'{kind} answered', clock)}

    def diagnose(s):
        briefs = _briefs(s)
        packet = {'task': 'diagnose', 'cycle': s['cycle_id'], 'goal': GOAL, 'captures': briefs,
                  'focus': (briefs[-1]['brief'] if briefs else None), 'trial_store': str(CP.SMAC3),
                  'closed_ideas': ledger(), 'roles': list(ROLES)}
        return _model('diagnose', s, packet, check_diagnosis, 'diagnosis')

    def propose(s):
        briefs = _briefs(s)
        focus = None
        if s.get('captures'):
            try:
                focus = json.loads(open(s['captures'][-1]['path']).read())
            except (OSError, ValueError):
                focus = None
        from .mapper import records as _peak_records
        packet = {'task': 'propose', 'cycle': s['cycle_id'], 'goal': GOAL, 'diagnosis': s['diagnosis'],
                  'peak_records': _peak_records(60),
                  'captures': briefs, 'live_policy': ((focus or {}).get('live') or {}).get('policy'),
                  'c_limits': deps.limits, 'closed_ideas': ledger(), 'roles': list(ROLES),
                  'replayable_rounds': [c['round_key'] for c in (s.get('captures') or ())]}
        out = _model('propose', s, packet, check_proposal, 'proposal')
        if 'proposal' in out:
            p = dict(out['proposal'])
            p['proposal_id'] = 'PP_' + sha({'cycle': s['cycle_id'], 'change': p['policy_change'], 'role': p['role']})
            p['frozen_sha256'] = sha({k: v for k, v in p.items() if not k.startswith('_')}, 64)
            out['proposal'] = p
        return out

    def run_c(s):
        p = s['proposal']
        focus = s['captures'][-1] if s.get('captures') else {}
        try:
            fcap = json.loads(open(focus['path']).read()) if focus else {}
        except (OSError, ValueError):
            fcap = {}
        inc = ((fcap.get('live') or {}).get('policy') or {})
        ch = p['policy_change']
        phase, phase_src = acts_in(p, s.get('diagnosis'))
        kind = 'screen' if phase in SCREEN_PHASES else 'smoke'
        budget_rounds = list(p['compute_budget'].get('rounds') or ())
        focus_rk = s['captures'][-1]['round_key'] if s.get('captures') else None
        smoke = dict(p.get('smoke') or {})
        plan = s.get('c_plan') or {
            'kind': kind, 'phase': phase, 'phase_source': phase_src,
            'exp_id': 'XPOL_' + p['proposal_id'][3:], 'proposal_id': p['proposal_id'], 'role': p['role'],
            'incumbent': {'commit': inc.get('loaded_commit'), 'switches': inc.get('switches'), 'version': inc.get('version')},
            'candidate': {'commit': inc.get('loaded_commit'),
                          'switches': dict(inc.get('switches') or {}, **(ch.get('env') or {})) if ch['type'] == 'env' else None,
                          'env_change': dict(ch.get('env') or {}) if ch['type'] == 'env' else None,
                          'code': ch.get('code') if ch['type'] == 'code' else None},
            'rounds': (budget_rounds[:_screen_rounds(deps.limits)] if kind == 'screen'
                       else [focus_rk if focus_rk else (budget_rounds or [None])[0]]),
            'workers': p['compute_budget'].get('workers'), 'wall_min': p['compute_budget'].get('wall_min'),
            'arms': ['incumbent', 'candidate'] if kind == 'screen' else ['candidate'],
            'smoke': ({'wall_min': SMOKE_WALL_MIN, 'overrides': dict(smoke.get('overrides') or {}),
                       'marker': smoke.get('marker')} if kind == 'smoke' else None),
            'choice': 'live-available scores only (the recovered key, the live target estimate)',
            'judge': 'published key, the frozen picks only', 'reject_if': p['reject_if'], 'frozen_at': clock()}
        if ch['type'] == 'code' and not (plan.get('candidate') or {}).get('built_commit'):
            return {'c_plan': plan, 'wait': 'a code change: the builder implements it on a branch before the C run '
                                            '(then: cli built <cycle> --commit <sha> --tree <C tree> --switch K=V)',
                    'status': 'run_c'}
        if deps.run_c is None:
            return {'c_plan': plan, 'wait': 'the C policy replay is not built yet (milestone 2); the plan is frozen',
                    'status': 'run_c'}
        try:
            r = deps.run_c(plan)
        except Exception as e:  # noqa: BLE001 -- a C-side error is a wait, retried on the next tick
            return {'c_plan': plan, 'wait': f'C run error (retried next tick): {type(e).__name__}: {str(e)[:300]}',
                    'status': 'run_c'}
        if r.get('state') == 'done':
            return {'c_plan': plan, 'c_result': r.get('result') or {}, 'status': 'c_done',
                    'log': _note(f'C comparison {plan["exp_id"]} done', clock)}
        if r.get('state') == 'failed':
            return {'c_plan': plan, 'failed': f'C comparison failed: {r.get("why")}'}
        return {'c_plan': plan, 'wait': f'C comparison {plan["exp_id"]}: {r.get("state")} {r.get("why") or ""}'.strip(),
                'status': 'run_c'}

    def review(s):
        from . import protocol as PT
        tp, src = PT.trial_protocol_of(s)
        if tp is not None and not PT.validate(tp) and not s.get('trial_protocol') \
                and not (s.get('proposal') or {}).get('trial_protocol'):
            return {'trial_protocol': {k: v for k, v in tp.items() if not str(k).startswith('_')},
                    'log': _note(f'trial protocol from {src}', clock)}       # recorded in the cycle's own state
        if tp is None or PT.validate(tp):
            # THE TRIAL PROTOCOL first (Boris 2026-12-03): the proposer restates its own trial -- rounds and rejection
            # conditions -- in the evaluator's vocabulary; the reviewer then checks it against the proposal's words
            packet = {'task': 'protocol', 'cycle': s['cycle_id'], 'proposal': s['proposal'],
                      'answer': 'ONLY the trial_protocol object {"rounds": N, "reject_if": [{"id", "kind", "params", '
                                '"text"}], "note"}: your proposal\'s full-fleet trial -- its round count and EVERY '
                                'rejection condition of its reject_if, each as one kind of the vocabulary with the '
                                'numbers of your own words ("text" quotes them). The baseline is never yours to give: '
                                'code freezes it as the incumbent\'s own rounds. A condition the vocabulary cannot '
                                'express: say so in "note" and leave it out.',
                      'kinds': PT.KIND_DOC, 'params': {k: list(v[0]) for k, v in PT.KINDS.items()},
                      'invalid_before': PT.validate(tp) if tp is not None else None}
            out = _model('protocol', s, packet, PT.validate, 'trial_protocol')
            if 'trial_protocol' in out:
                out['trial_protocol'] = {k: v for k, v in out['trial_protocol'].items() if not k.startswith('_')}
            return out
        res = s.get('c_result') or {}
        code = code_decision(res)
        packet = {'task': 'policy_review', 'cycle': s['cycle_id'], 'goal': GOAL, 'proposal': s['proposal'],
                  'diagnosis': s['diagnosis'], 'captures': _briefs(s), 'c_plan': s.get('c_plan'), 'c_result': res,
                  'code_decision': code, 'trial_protocol': tp,
                  'protocol_check': 'the trial_protocol must state exactly the proposal\'s trial round count and '
                                    'rejection conditions (kinds and numbers); the baseline is frozen by code as the '
                                    'incumbent\'s own rounds'}
        out = _model('policy_review', s, packet,
                     lambda a: None if a.get('recommendation') in RECS else 'recommendation not ADVANCE / MORE_EVIDENCE / REJECT',
                     'review')
        if 'review' in out:
            rv = dict(out['review'])
            rv['code_decision'] = code
            rv['decision'] = min((rv['recommendation'], code), key=RECS.index)    # lower, never raise
            out['review'] = rv
        return out

    def approve(s):
        p = s['proposal']
        v = interrupt({'cycle': s['cycle_id'], 'proposal_id': p['proposal_id'], 'role': p['role'],
                       'change': p['policy_change'], 'mechanism': p['mechanism'], 'reject_if': p['reject_if'],
                       'c_result': s.get('c_result'), 'review': {k: s['review'].get(k) for k in
                                                                 ('decision', 'recommendation', 'why', 'checks')},
                       'ask': 'Approve a full-fleet trial of this policy version (loaded after a submission)?'})
        v = dict(v or {})
        ok = bool(v.get('approved')) and bool(v.get('by')) and bool(v.get('ref'))
        return {'approval': {'approved': ok, 'by': v.get('by'), 'ref': v.get('ref'), 'at': clock(),
                             'raw': v if not ok and v.get('approved') else None},
                'status': 'approved' if ok else 'not approved', 'log': _note(f'approval: {ok} by {v.get("by")}', clock)}

    def promote(s):
        if deps.promote is None:
            return {'wait': 'promotion is not built yet (milestone 3)', 'status': 'promote'}
        r = deps.promote(s)
        if r.get('wait'):
            return {'wait': r['wait'], 'status': 'promote'}
        return {'promotion': r, 'status': 'promoted', 'log': _note(f'promoted {r.get("bundle_id")}', clock)}

    def observe(s):
        if deps.observe is None:
            return {'wait': 'observation is not built yet (milestone 3)', 'status': 'observe'}
        r = deps.observe(s)
        if not r.get('final'):
            return {'observation': r, 'wait': r.get('why') or 'observing the trial rounds', 'status': 'observe'}
        return {'observation': r, 'status': 'observed', 'log': _note(f'observed: {r.get("verdict")}', clock)}

    def close(s):
        why = s.get('failed')
        if not why:
            rv = s.get('review') or {}
            if rv and rv.get('decision') != 'ADVANCE':
                why = f'review: {rv.get("decision")} ({rv.get("why")})'
            elif s.get('approval') and not s['approval'].get('approved'):
                why = f'not approved by {s["approval"].get("by")}'
            else:
                ob = s.get('observation') or {}
                why = f'observed: {ob.get("verdict")}' + (f' -- {str(ob.get("why"))[:400]}' if ob.get('why') else '')
        interrupted = (s.get('observation') or {}).get('verdict') == 'INTERRUPTED'
        ended = 'ENDED EARLY' in str(why)
        obs = s.get('observation') or {}
        rec = {'cycle': s.get('cycle_id'), 'at': clock(), 'why': why,
               'verdict': obs.get('verdict'),
               'meaning': ({'KEEP': 'not rejected by its frozen protocol -- NOT a demonstrated score gain',
                            'ROLLBACK': 'rejected (a protocol condition, an abort, an UNKNOWN or confounding)',
                            'INTERRUPTED': 'not judged: its settings were changed outside the loop'}
                           .get(obs.get('verdict'))),
               'trial_stats': obs.get('trial_stats'), 'baseline_mean': (obs.get('baseline_stats') or {}).get('mean_margin'),
               'kind': ('ended' if ended else
                        'defect' if (str(why).startswith('DEFECT:') or ': invalid answer' in str(why)
                                     or 'session failed' in str(why) or interrupted) else 'idea'),
               'opportunity': (s.get('diagnosis') or {}).get('opportunity'),
               'role': (s.get('proposal') or s.get('diagnosis') or {}).get('role'),
               'change': (s.get('proposal') or {}).get('policy_change'),
               'proposal_id': (s.get('proposal') or {}).get('proposal_id'),
               'c_result': s.get('c_result'), 'decision': (s.get('review') or {}).get('decision')}
        policy_dir().mkdir(parents=True, exist_ok=True)
        with open(ledger_path(), 'a') as f:
            f.write(json.dumps(rec, default=str) + '\n')
        return {'closed': {'why': why, 'at': clock()}, 'status': 'closed', 'log': _note(f'closed: {why}', clock)}

    g = StateGraph(Cycle)
    for name, fn in (('capture', capture), ('diagnose', diagnose), ('propose', propose), ('run_c', run_c),
                     ('review', review), ('approve', approve), ('promote', promote), ('observe', observe),
                     ('close', close)):
        g.add_node(name, fn)
    targets = list(NODES) + [END]
    g.add_conditional_edges(START, route, targets)
    for name in NODES:
        if name == 'close':
            g.add_edge('close', END)
        else:
            g.add_conditional_edges(name, route, targets)
    return g


def _screen_rounds(limits):
    """The screen's rounds that fit ONE experiment's hours on C (the profile's c_max_hours_per_experiment; Boris
    2026-12-03 "Enforce C's budget at launch"): two arms per round at the replay's wall time."""
    from .cbudget import screen_rounds_that_fit
    lim = limits or {}
    wall = float((lim.get('replay') or {}).get('wall_min_per_arm') or 35.0)
    try:
        cap = float(lim.get('c_max_hours_per_experiment') or 0.0)
    except (TypeError, ValueError):
        cap = 0.0
    return screen_rounds_that_fit(cap, wall, arms=2, wanted=SCREEN_MAX_ROUNDS)


def code_decision(res):
    """The code's decision from the C evidence. A SMOKE run: ADVANCE when the candidate's arm finished error-free and its
    mechanism fired (or no marker was named: the reviewer judges), else REJECT. A SCREEN: ADVANCE when the candidate's
    frozen pick beat the incumbent's at the published key on more than half of the replayed rounds and on average; no
    evidence: MORE_EVIDENCE."""
    if res.get('kind') == 'smoke':
        if not res.get('ok'):
            return 'REJECT'
        return 'ADVANCE' if res.get('fired') in (True, None) else 'REJECT'
    rows = [r for r in (res.get('rounds') or ()) if r.get('candidate') is not None and r.get('incumbent') is not None]
    if not rows:
        return 'MORE_EVIDENCE'
    d = [float(r['candidate']) - float(r['incumbent']) for r in rows]
    wins = sum(1 for x in d if x > 1e-9)
    if wins * 2 > len(d) and sum(d) / len(d) > 0:
        return 'ADVANCE'
    return 'REJECT'


class Loop:
    """The compiled graph on its SQLite checkpoints, and the operator's verbs."""

    def __init__(self, deps, db=None):
        self.deps = deps
        db = db or (policy_dir() / 'graph.db')
        policy_dir().mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(str(db), check_same_thread=False)
        self.app = build(deps).compile(checkpointer=SqliteSaver(self.con))

    @staticmethod
    def cfg(cid):
        return {'configurable': {'thread_id': cid}}

    def state(self, cid):
        st = self.app.get_state(self.cfg(cid))
        vals = dict(st.values or {})
        ints = [i.value for t in (st.tasks or ()) for i in (getattr(t, 'interrupts', None) or ())]
        return vals, list(st.next or ()), ints

    def start(self, cid, rounds):
        """A new cycle (idempotent: an existing thread is only resumed)."""
        vals, _nxt, _ints = self.state(cid)
        if vals.get('cycle_id'):
            return self.advance(cid)
        self.app.invoke({'cycle_id': cid, 'rounds': list(rounds), 'status': 'new',
                         'log': _note(f'cycle {cid} on {len(rounds)} round(s)', self.deps.clock)}, self.cfg(cid))
        return self.state(cid)

    def advance(self, cid):
        """One tick of a cycle: nothing while it waits for an approval; else from its first unfinished step."""
        vals, nxt, ints = self.state(cid)
        if ints or vals.get('closed'):
            return vals, nxt, ints
        self.app.invoke({'wait': ''}, self.cfg(cid))
        return self.state(cid)

    def close_defect(self, cid, why):
        """An operator ends a cycle whose evidence was wrong (an instrument defect, not a failed idea)."""
        vals, _nxt, _ints = self.state(cid)
        if vals.get('closed'):
            return self.state(cid)
        self.app.update_state(self.cfg(cid), {'failed': f'DEFECT: {why}', 'wait': ''})
        self.app.invoke(None, self.cfg(cid))
        vals, nxt, ints = self.state(cid)
        if not vals.get('closed'):                    # the update landed while an approval was pending: route again
            self.app.invoke({'wait': ''}, self.cfg(cid))
        return self.state(cid)

    STEP_FIELDS = {'diagnose': ('diagnosis', 'proposal', 'c_plan', 'c_result', 'trial_protocol', 'review'),
                   'propose': ('proposal', 'c_plan', 'c_result', 'trial_protocol', 'review'),
                   'run_c': ('c_plan', 'c_result', 'review'), 'review': ('review',),
                   'protocol': ('trial_protocol', 'review', 'approval', 'promotion', 'observation')}

    def redo(self, cid, step, why):
        """An operator re-runs one step of an open cycle (and everything after it): its fields cleared, its session's
        files archived under handoffs/<cycle>/redo_<n>/, the reason logged."""
        vals, _nxt, ints = self.state(cid)
        if vals.get('closed') or ints:
            raise ValueError(f'{cid} is closed or waits for an approval')
        if step not in self.STEP_FIELDS:
            raise ValueError(f'step must be one of {sorted(self.STEP_FIELDS)}')
        pr = vals.get('promotion') or {}
        if pr.get('dir'):
            from pathlib import Path as _P
            if (_P(pr['dir']) / 'loaded.json').exists():
                raise ValueError(f'{cid}: its bundle {pr.get("bundle_id")} is loaded -- a step before it cannot be redone')
        from .. import review as RV
        kinds = {'diagnose': ('diagnose', 'propose', 'protocol', 'policy_review'),
                 'propose': ('propose', 'protocol', 'policy_review'), 'run_c': ('policy_review',),
                 'review': ('policy_review',), 'protocol': ('protocol', 'policy_review')}[step]
        d = RV.packet_dir(cid)
        n = 1 + sum(1 for x in d.glob('redo_*'))
        arch = d / f'redo_{n}'
        arch.mkdir()
        for k in kinds:
            for f in d.glob(f'{k}_*'):
                f.rename(arch / f.name)
            for f in d.glob({'diagnose': 'diagnosis.json', 'propose': 'proposal.json',
                             'policy_review': 'policy_review.json', 'protocol': 'trial_protocol.json'}[k]):
                f.rename(arch / f.name)
        upd = {f: None for f in self.STEP_FIELDS[step]}
        upd.update(wait='', log=_note(f'redo {step}: {why}', self.deps.clock))
        self.app.update_state(self.cfg(cid), upd)
        return self.advance(cid)

    def built(self, cid, commit, tree, switches, marker=None):
        """The builder registers a code change: its commit, its replay tree on C and the settings that switch it on
        (default off, so the incumbent arm runs the same tree unchanged); the cycle's C run and promotion use them. A
        marker (the log line the built code writes when it acts) replaces the proposal's for the smoke run."""
        vals, _nxt, _ints = self.state(cid)
        plan = dict(vals.get('c_plan') or {})
        if not plan or not (plan.get('candidate') or {}).get('code'):
            raise ValueError(f'{cid} waits for no code change')
        if not switches:
            raise ValueError('a built code change needs the settings that switch it on')
        plan['candidate'] = dict(plan['candidate'], built_commit=commit, env_change=dict(switches))
        plan['tree'] = tree
        if marker and plan.get('smoke'):
            plan['smoke'] = dict(plan['smoke'], marker=marker, marker_from='the builder')
        self.app.update_state(self.cfg(cid), {'c_plan': plan, 'wait': '',
                                              'log': _note(f'built: {commit} ({tree})', self.deps.clock)})
        return self.advance(cid)

    def fail(self, cid, why):
        """End an open cycle on a failure of its own step (e.g. the change could not be built): the ledger records it
        as an idea's outcome, not an instrument defect."""
        vals, _nxt, ints = self.state(cid)
        if vals.get('closed'):
            return self.state(cid)
        self.app.update_state(self.cfg(cid), {'failed': why, 'wait': ''})
        self.app.invoke(None, self.cfg(cid))
        vals, nxt, ints = self.state(cid)
        if not vals.get('closed'):
            self.app.invoke({'wait': ''}, self.cfg(cid))
        return self.state(cid)

    def reopen(self, cid, why):
        """An operator re-opens a cycle that a TOOL DEFECT closed (not its idea): the closure, the failure and the C
        result cleared, the cycle back at its first unfinished step."""
        vals, _nxt, _ints = self.state(cid)
        if not vals.get('closed'):
            raise ValueError(f'{cid} is not closed')
        self.app.update_state(self.cfg(cid), {'closed': None, 'failed': None, 'c_result': None, 'wait': '',
                                              'log': _note(f'reopened: {why}', self.deps.clock)})
        return self.advance(cid)

    def repromote(self, cid, why):
        """A bundle not yet loaded is written again (a newer loader template, a live tree that moved): the promotion and
        observation cleared, the promote step re-run against the live tree as it is now."""
        from pathlib import Path
        vals, _nxt, ints = self.state(cid)
        pr = vals.get('promotion') or {}
        if vals.get('closed') or ints or not pr:
            raise ValueError(f'{cid} has no open promotion')
        if (Path(pr['dir']) / 'loaded.json').exists():
            raise ValueError(f'{cid}: the bundle {pr.get("bundle_id")} is loaded')
        self.app.update_state(self.cfg(cid), {'promotion': None, 'observation': None, 'wait': '',
                                              'log': _note(f're-promote: {why}', self.deps.clock)})
        return self.advance(cid)

    def decide(self, cid, approved, by, ref):
        """The operator's answer to a pending approval."""
        _vals, _nxt, ints = self.state(cid)
        if not ints:
            raise ValueError(f'{cid} has no pending approval')
        self.app.invoke(Command(resume={'approved': bool(approved), 'by': by, 'ref': ref}), self.cfg(cid))
        return self.state(cid)
