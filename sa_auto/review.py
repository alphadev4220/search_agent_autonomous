"""Reasoning and review handoffs, and the code that turns a review into a decision.

* Sessions are SHORT and triggered by evidence: the controller writes a packet when an experiment reaches QUESTION
  (reasoner) or REVIEWING (reviewer) and collects the answer on a later tick; no session waits for an experiment.
* Backends: 'file' (an answer file appears in handoffs/<exp>/ -- a human or an external session writes it),
  'rules' (deterministic code checks; tests and the demonstration), 'claude' (a headless session, inactive unless the
  system is ACTIVE and the budget profile allows model sessions).
* The reviewer cannot change evidence or budgets and cannot upgrade a decision past what the PREDECLARED criteria give;
  it can only veto (REJECT / ask CONFIRM). A reviewer must be a different actor from the plan's author.
* DISCOVERY and REPLAY results are capped at CONFIRM: an oracle-assisted result is never deployable.
"""
import json
import os
import subprocess
import time
from pathlib import Path

from . import config as C

ORDER = {'REJECT': 0, 'CONTINUE': 1, 'CONFIRM': 2, 'ACCEPT': 3}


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
    }
    crit, why = evaluate_criteria(plan, ev)
    if not all(v for k, v in checks.items() if k != 'attribution'):
        rec = 'REJECT'
    elif crit == 'meets':
        rec = 'ACCEPT' if ev.get('mode') == 'CONFIRMATION' else 'CONFIRM'
    elif crit == 'fails':
        rec = 'REJECT'
    else:
        rec = 'CONTINUE'
    return {'recommendation': rec, 'checks': checks, 'criteria': crit, 'why': why, 'reviewer': 'rules-reviewer-v1',
            'notes': 'parameter changes are JOINT (several axes moved together): an association, not an isolated effect'}


def decide(plan, evidence, verdict):
    """Code's decision from the predeclared criteria, capped by mode and by the reviewer (who can only lower it)."""
    crit, why = evaluate_criteria(plan, evidence)
    code = {'meets': 'ACCEPT', 'fails': 'REJECT', 'inconclusive': 'CONTINUE'}[crit]
    if evidence.get('mode') != 'CONFIRMATION' and code == 'ACCEPT':
        code = 'CONFIRM'                                   # discovery / replay can only ask for confirmation
    rv = (verdict or {}).get('recommendation')
    if rv not in ORDER:
        return None, 'no valid reviewer recommendation yet'
    final = code if ORDER[rv] >= ORDER[code] else rv       # the reviewer can lower, never raise
    if code == 'CONTINUE' and rv == 'CONFIRM':
        final = 'CONTINUE'
    return final, f'criteria: {why}; code {code}; reviewer {rv} -> {final}'


class Sessions:
    """Packets out, answers in. One instance per controller."""

    def __init__(self, backend='rules', claude_bin='/mnt/work/bin/claude-latest', model='claude-opus-5-5',
                 reviewer_agent='sa-auto-reviewer', reasoner_agent='sa-auto-reasoner', timeout_s=1200):
        self.backend = backend
        self.claude_bin, self.model = claude_bin, model
        self.agents = {'review': reviewer_agent, 'reason': reasoner_agent}
        self.timeout_s = timeout_s

    def request(self, kind, exp_id, packet, author=None):
        d = packet_dir(exp_id)
        pk = d / f'{kind}_packet.json'
        if not pk.exists():
            write_json_atomic(pk, dict(packet, requested_at=time.time(), author=author))
        if self.backend == 'rules' and kind == 'review':
            ans = d / 'review_verdict.json'
            if not ans.exists():
                write_json_atomic(ans, rules_review(json.loads(pk.read_text())))
        elif self.backend == 'claude':
            self._start_claude(kind, exp_id, pk)
        return str(pk)

    def collect(self, kind, exp_id):
        d = packet_dir(exp_id)
        ans = d / ('review_verdict.json' if kind == 'review' else 'plan.json')
        if ans.exists():
            try:
                return json.loads(ans.read_text())
            except json.JSONDecodeError:
                return None
        if self.backend == 'claude':
            return self._collect_claude(kind, exp_id)
        return None

    # ---- the headless session backend (inactive unless the system is ACTIVE) ------------------------------------
    def _start_claude(self, kind, exp_id, pk):
        if not C.is_active():
            return
        d = pk.parent
        marker = d / f'{kind}_session.started'
        if marker.exists():
            return                                         # one session per packet; no session waits on experiments
        prompt = (f'You are the {"independent REVIEWER" if kind == "review" else "REASONER"} of experiment {exp_id}. '
                  f'Read {pk}. Answer with ONE JSON object as your final message, written also to '
                  f'{d / ("review_verdict.json" if kind == "review" else "plan.json")}. Never edit evidence, budgets or '
                  'any file outside that answer.')
        out = d / f'{kind}_session.jsonl'
        with open(out, 'w') as f:
            subprocess.Popen(['timeout', str(self.timeout_s), self.claude_bin, '-p', '--agent', self.agents[kind],
                              '--model', self.model, '--output-format', 'stream-json', '--verbose', prompt],
                             stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=str(C.ROOT),
                             start_new_session=True)
        marker.write_text(str(time.time()))

    def _collect_claude(self, kind, exp_id):
        return None                                        # the session writes its answer file; collect() reads it
