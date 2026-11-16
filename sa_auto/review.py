"""Reasoning, interpretation and review sessions, and the code that turns a review into a decision.

THE MODEL POLICY (config.MODEL_POLICY, Boris 2026-11-16): search ('reason'), experiment interpretation ('interpret': the
follow-up plan from a parent's evidence) and independent review ('review') each run as a SEPARATE short session on
claude-opus-5-5 at high effort. Code owns scheduling, validation, scoring and budgets; a session is started per
experiment step (at most MAX_SESSIONS_PER_EXPERIMENT_KIND per experiment and kind), never per GATK evaluation.

* Every session records the REQUESTED model and effort and the ACTUAL model(s) that answered (read from the session's
  own stream log: the init event and every assistant message). An answer from any other model is a FALLBACK: it is
  recorded, its experiment carries the different condition, and it can never produce an ACCEPT.
* The approved model-usage budget is checked before a session starts (governor.model_allowed). Refused = the step waits;
  no other model or backend is substituted.
* Backends: 'claude' (headless sessions; needs ACTIVE + an approved profile), 'file' (a human or an external process
  writes the answer file; its model is whatever the file declares, else 'unrecorded'), 'rules' (the deterministic code
  reviewer for tests and the demonstration; always a recorded fallback).
* The reviewer receives the FROZEN protocol (plan + its hash, criteria, rejection conditions, expectations) and the RAW
  evidence (every artifact's path and sha256), not only the summary. It cannot change evidence or budgets, can only
  lower code's decision, and must be a different session from the plan's author.
* DISCOVERY and REPLAY results are capped at CONFIRM: an oracle-assisted result is never deployable.
"""
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

from . import config as C

ORDER = {'REJECT': 0, 'CONTINUE': 1, 'CONFIRM': 2, 'ACCEPT': 3}
ANSWER = {'review': 'review_verdict.json', 'reason': 'plan.json', 'interpret': 'plan.json'}


def packet_dir(exp_id):
    d = C.HANDOFFS / exp_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_json_atomic(path, obj):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(obj, indent=1, sort_keys=True, default=str))
    os.replace(tmp, path)


def evaluate_criteria(plan, evidence):
    """The PREDECLARED criteria (frozen in the plan) against the measured evidence: 'meets' | 'fails' | 'inconclusive'."""
    cr = plan.get('criteria') or {}
    metric = cr.get('metric', 'best_minus_baseline')
    v = evidence.get(metric)
    if v is None:
        return 'inconclusive', f'{metric} not measured'
    if evidence.get('scored', 0) < int(cr.get('min_scored', 1)):
        return 'inconclusive', f'only {evidence.get("scored")} scored config(s) (< {cr.get("min_scored", 1)})'
    if v >= float(cr.get('accept_at_least', 0.02)):
        return 'meets', f'{metric} {v:+.4f} >= {cr.get("accept_at_least", 0.02)}'
    if v < float(cr.get('reject_below', 0.0)):
        return 'fails', f'{metric} {v:+.4f} < {cr.get("reject_below", 0.0)}'
    return 'inconclusive', f'{metric} {v:+.4f} between the reject and accept thresholds'


def rules_review(packet):
    """The deterministic reviewer: attribution, leakage and fairness checks on the frozen packet."""
    plan, ev = packet['plan'], packet['evidence']
    checks = {
        'baseline_reproduced': ev.get('baseline') is not None,
        'attribution': 'joint' if ev.get('components_best_vs_baseline') else 'unknown',
        'leakage_free': not (ev.get('mode') in ('DISCOVERY', 'REPLAY') and plan.get('claims_deployable')),
        'fair_budget': (ev.get('costs') or {}).get('evaluations', 0) <=
        int((plan.get('resources') or {}).get('evals', 10 ** 9)),
        'failures_counted': 'engine_s_failed' in (ev.get('costs') or {}),
        'raw_evidence_present': bool(packet.get('raw_evidence')),
    }
    crit, why = evaluate_criteria(plan, ev)
    if not all(v for k, v in checks.items() if k != 'attribution'):
        rec = 'REJECT'
    elif crit == 'meets':
        rec = 'ACCEPT' if ev.get('mode') in ('CONFIRMATION', 'CALIBRATION') else 'CONFIRM'
    elif crit == 'fails':
        rec = 'REJECT'
    else:
        rec = 'CONTINUE'
    return {'recommendation': rec, 'checks': checks, 'criteria': crit, 'why': why, 'reviewer': 'rules-reviewer-v1',
            'notes': 'parameter changes are JOINT (several axes moved together): an association, not an isolated effect'}


def decide(plan, evidence, verdict):
    """Code's decision from the predeclared criteria, capped by mode, by the reviewer (who can only lower it), and by
    the review's model condition (a fallback review never yields ACCEPT)."""
    crit, why = evaluate_criteria(plan, evidence)
    code = {'meets': 'ACCEPT', 'fails': 'REJECT', 'inconclusive': 'CONTINUE'}[crit]
    truncated = str(evidence.get('ended_early') or '').startswith('yielded')
    if code == 'REJECT' and truncated:
        # a search cut short for priority work: its best-found value is a lower bound, so "not reached" is unproven
        code, why = 'CONTINUE', f'{why}; but the run was drained ({evidence["ended_early"]}): a REJECT needs the full run'
    if evidence.get('mode') not in ('CONFIRMATION', 'CALIBRATION') and code == 'ACCEPT':
        code = 'CONFIRM'                                   # discovery / replay can only ask for confirmation
    rv = (verdict or {}).get('recommendation')
    if rv not in ORDER:
        return None, 'no valid reviewer recommendation yet'
    final = code if ORDER[rv] >= ORDER[code] else rv       # the reviewer can lower, never raise
    if code == 'CONTINUE' and rv == 'CONFIRM':
        final = 'CONTINUE'
    if truncated and final == 'REJECT':
        final = 'CONTINUE'                                 # nor can the reviewer reject on a truncated search
    if evidence.get('mode') == 'CALIBRATION' and final in ('CONTINUE', 'CONFIRM'):
        final = 'REJECT' if code == 'REJECT' else final    # a calibration either reproduces or it does not
    note = ''
    s = (verdict or {}).get('_session') or {}
    if s.get('fallback'):
        note = (f'; the review ran on {s.get("actual_models")}, not the requested {s.get("requested_model")} '
                f'(effort {s.get("requested_effort")}): a DIFFERENT condition')
        if final == 'ACCEPT':
            final = 'CONFIRM'
            note += ' -> capped at CONFIRM until a review on the requested model'
    return final, f'criteria: {why}; code {code}; reviewer {rv} -> {final}{note}'


def parse_session_log(path):
    """What a headless session's stream log says actually happened: the models that answered (init + every assistant
    message + the result's modelUsage), cost, tokens, error, whether it ended."""
    out = {'actual_models': [], 'auxiliary_models': [], 'init_model': None, 'cost_usd': None, 'tokens': 0,
           'is_error': None, 'ended': False, 'result_text': None}
    models, usage_models = set(), set()
    p = Path(path)
    if not p.exists():
        return out
    for ln in p.read_text(errors='replace').splitlines():
        if not ln.startswith('{'):
            continue
        try:
            d = json.loads(ln)
        except json.JSONDecodeError:
            continue
        t = d.get('type')
        if t == 'system' and d.get('subtype') == 'init':
            out['init_model'] = d.get('model')
            if d.get('model'):
                models.add(d['model'])
        elif t == 'assistant':
            m = (d.get('message') or {}).get('model')
            if m:
                models.add(m)
        elif t == 'result':
            out['ended'] = True
            out['is_error'] = bool(d.get('is_error'))
            out['cost_usd'] = d.get('total_cost_usd')
            u = d.get('usage') or {}
            out['tokens'] = int(u.get('input_tokens') or 0) + int(u.get('output_tokens') or 0)
            out['result_text'] = d.get('result')
            for m in (d.get('modelUsage') or {}):
                usage_models.add(m)
    # the session's OWN model = the init model and every assistant message; modelUsage also lists the CLI's auxiliary
    # calls (e.g. a small model naming the session) -- recorded apart, they do not make the session a fallback
    out['actual_models'] = sorted(models)
    out['auxiliary_models'] = sorted(usage_models - models)
    return out


def extract_json(text):
    """The last JSON object in a session's final message (a ```json fence or a bare {...}), or None."""
    if not text:
        return None
    import re as _re
    for m in reversed(list(_re.finditer(r'```(?:json)?\s*(\{.*?\})\s*```', text, _re.S))):
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    end = text.rfind('}')
    while end != -1:
        depth, i = 0, end
        while i >= 0:
            depth += {'}': 1, '{': -1}.get(text[i], 0)
            if depth == 0:
                try:
                    return json.loads(text[i:end + 1])
                except json.JSONDecodeError:
                    break
            i -= 1
        end = text.rfind('}', 0, end)
    return None


class Sessions:
    """Packets out, answers in, every session's model recorded. One instance per controller."""

    def __init__(self, backend='rules', governor=None, claude_bin='/mnt/work/bin/claude-latest',
                 reviewer_agent='sa-auto-reviewer', reasoner_agent='sa-auto-reasoner', timeout_s=1800, popen=None):
        self.backend, self.gov = backend, governor
        self.claude_bin = claude_bin
        self.agents = {'review': reviewer_agent, 'reason': reasoner_agent, 'interpret': reasoner_agent}
        self.timeout_s = timeout_s
        self._popen = popen or subprocess.Popen

    def request(self, kind, exp_id, packet, author=None):
        """Make sure the step's session exists or was answered. Returns {'state': answered|started|pending|refused}."""
        pol = C.model_policy(kind)
        d = packet_dir(exp_id)
        pk = d / f'{kind}_packet.json'
        if not pk.exists():
            write_json_atomic(pk, dict(packet, requested_at=time.time(), author=author, kind=kind,
                                       requested_model=pol['model'], requested_effort=pol['effort']))
        ans = d / ANSWER[kind]
        if ans.exists():
            return {'state': 'answered'}
        if self.backend == 'rules':
            if kind != 'review':
                return {'state': 'pending', 'why': 'the rules backend writes no plans: a plan file is needed'}
            v = rules_review(json.loads(pk.read_text()))
            write_json_atomic(d / 'review_session.json', {
                'kind': kind, 'backend': 'rules', 'requested_model': pol['model'], 'requested_effort': pol['effort'],
                'actual_models': ['rules-reviewer-v1 (code)'], 'session_id': f'rules:{exp_id}', 'started': time.time(),
                'fallback': True, 'why': 'the deterministic code reviewer, not the requested model'})
            write_json_atomic(ans, v)
            return {'state': 'answered'}
        if self.backend == 'file':
            return {'state': 'pending', 'why': f'waiting for {ans}'}
        rec_path = d / f'{kind}_session.json'
        if rec_path.exists():                              # one session per experiment and kind
            return {'state': 'started'}
        if self.gov is None:
            return {'state': 'refused', 'why': 'no governor: model sessions are not authorized'}
        ok, why = self.gov.model_allowed(kind)
        if not ok:
            write_json_atomic(d / f'{kind}_session_refused.json', {'why': why, 'ts': time.time()})
            return {'state': 'refused', 'why': why}
        sid = str(uuid.uuid4())
        log = d / f'{kind}_session.jsonl'
        prompt = (f'You are the {"independent REVIEWER" if kind == "review" else "REASONER"} of experiment {exp_id} '
                  f'({kind}). Read {pk}. Answer with ONE JSON object as your final message, written also to {ans}. '
                  'Never edit evidence, budgets or any file outside that answer.')
        argv = ['timeout', str(self.timeout_s), self.claude_bin, '-p', '--agent', self.agents[kind],
                '--model', pol['model'], '--effort', pol['effort'], '--session-id', sid,
                '--output-format', 'stream-json', '--verbose', prompt]
        write_json_atomic(rec_path, {'kind': kind, 'backend': 'claude', 'requested_model': pol['model'],
                                     'requested_effort': pol['effort'], 'session_id': sid, 'started': time.time(),
                                     'log': str(log), 'argv': argv[:-1], 'budget_check': why})
        self.gov.charge_model_start(exp_id, kind, sid)     # counted at the start: a session that dies still costs
        with open(log, 'w') as f:
            self._popen(argv, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=str(C.ROOT),
                        start_new_session=True)
        return {'state': 'started'}

    def session_meta(self, kind, exp_id, answer=None):
        """The requested vs actual model record of this step's session (and its usage, charged once)."""
        d = packet_dir(exp_id)
        pol = C.model_policy(kind)
        rec_path = d / f'{kind}_session.json'
        if self.backend == 'file' or not rec_path.exists():
            m = (answer or {}).get('reviewer_model') or (answer or {}).get('model') or 'unrecorded'
            return {'kind': kind, 'backend': 'file', 'requested_model': pol['model'], 'requested_effort': pol['effort'],
                    'actual_models': [m], 'fallback': m != pol['model'], 'session_id': f'file:{exp_id}:{kind}'}
        rec = json.loads(rec_path.read_text())
        if rec.get('backend') == 'rules':
            return rec
        got = parse_session_log(rec['log'])
        rec.update(actual_models=got['actual_models'], auxiliary_models=got['auxiliary_models'],
                   init_model=got['init_model'], cost_usd=got['cost_usd'], tokens=got['tokens'],
                   is_error=got['is_error'], ended=got['ended'])
        rec['fallback'] = (not got['actual_models']) or any(m != rec['requested_model'] for m in got['actual_models'])
        rec['effort_reported'] = None                      # the stream does not report the effort; requested is recorded
        if got['ended'] and self.gov is not None:
            self.gov.charge_model_usage(exp_id, kind, rec['session_id'], got['cost_usd'], got['tokens'])
        return rec

    def collect(self, kind, exp_id):
        """The answer with its session record under '_session', or None while there is none."""
        d = packet_dir(exp_id)
        ans = d / ANSWER[kind]
        if not ans.exists() and self.backend == 'claude' and (d / f'{kind}_session.json').exists():
            # a reviewer / reasoner has no write permission: its answer is the JSON of its FINAL MESSAGE, which code
            # copies into the answer file, saying so
            rec = json.loads((d / f'{kind}_session.json').read_text())
            got = parse_session_log(rec['log'])
            obj = extract_json(got.get('result_text')) if got['ended'] and not got['is_error'] else None
            if isinstance(obj, dict):
                obj['_answer_source'] = 'the session\'s final message (copied by code; the session wrote no file)'
                write_json_atomic(ans, obj)
        if not ans.exists():
            return None
        try:
            a = json.loads(ans.read_text())
        except json.JSONDecodeError:
            return None
        a = dict(a)
        a['_session'] = self.session_meta(kind, exp_id, a)
        return a
