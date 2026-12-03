"""The policy loop's model sessions: sa_auto.review.Sessions with three more kinds (diagnose, propose, policy_review),
each its own agent and its own short session on the model policy's model (claude-opus-5-5, effort high), started only
under the governor's model budget, the requested and actual models recorded. A session's answer is the JSON of its final
message, copied by code (the agents are read-only). The 'file' backend (tests) reads answers written by hand."""
import json
import subprocess
import time
import uuid

from .. import config as C
from .. import review as RV

ANSWER = {'diagnose': 'diagnosis.json', 'propose': 'proposal.json', 'policy_review': 'policy_review.json',
          'build': 'build.json', 'protocol': 'trial_protocol.json'}
AGENTS = {'diagnose': 'policy-diagnoser', 'propose': 'policy-proposer', 'policy_review': 'policy-reviewer',
          'build': 'policy-builder', 'protocol': 'policy-proposer'}
ROLE = {'diagnose': 'DIAGNOSER', 'propose': 'PROPOSER', 'policy_review': 'independent REVIEWER', 'build': 'BUILDER',
        'protocol': 'PROPOSER (restating your trial protocol; answer what the packet\'s "answer" asks, not a proposal)'}
#: the builder's session: edit tools in ONE scratch worktree (its working directory; acceptEdits lets it write there and
#: in its packet folder, nowhere else), no shell, a longer clock
BUILD_TIMEOUT_S = 3600
#: what the sessions may READ besides sa_auto's own folder (the agents have Read / Grep / Glob only -- no write tool):
#: the miner's code, the trial stores, the recovered and published keys, the improvement daemon's round records
READ_DIRS = ('/mnt/work/minos_subnet', '/mnt/work/minos/smac3', '/mnt/work/minos/truth', '/mnt/work/minos/reveals',
             '/mnt/work/miner_improvement/manifests')


def extract_outer_json(text):
    """The OUTERMOST JSON object in a final message (the answer), not the last inner one: every '{' is tried with a
    decoder, the object spanning the most text wins (a proposal's nested `smoke` object is inside it)."""
    if not text:
        return None
    dec = json.JSONDecoder()
    best, span = None, -1
    i = text.find('{')
    while i != -1:
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            obj, end = None, i
        if isinstance(obj, dict) and end - i > span:
            best, span = obj, end - i
        i = text.find('{', i + 1 if obj is None else end)
    return best


class PolicySessions(RV.Sessions):
    def __init__(self, backend='claude', governor=None, claude_bin='/mnt/work/bin/claude-latest', timeout_s=1800,
                 popen=None):
        super().__init__(backend=backend, governor=governor, claude_bin=claude_bin, timeout_s=timeout_s, popen=popen)
        self.agents = dict(self.agents, **AGENTS)

    def request(self, kind, exp_id, packet, author=None):
        """As Sessions.request, for the policy kinds: the packet once, then one session per cycle and kind."""
        if kind not in ANSWER:
            return super().request(kind, exp_id, packet, author)
        pol = C.model_policy(kind)
        d = RV.packet_dir(exp_id)
        pk = d / f'{kind}_packet.json'
        if not pk.exists():
            RV.write_json_atomic(pk, dict(packet, requested_at=time.time(), author=author, kind=kind,
                                          requested_model=pol['model'], requested_effort=pol['effort']))
        ans = d / ANSWER[kind]
        if ans.exists():
            return {'state': 'answered'}
        if self.backend == 'file':
            return {'state': 'pending', 'why': f'waiting for {ans}'}
        rec_path = d / f'{kind}_session.json'
        if rec_path.exists():
            return {'state': 'started'}
        if self.gov is None:
            return {'state': 'refused', 'why': 'no governor: model sessions are not authorized'}
        ok, why = self.gov.model_allowed(kind)
        if not ok:
            RV.write_json_atomic(d / f'{kind}_session_refused.json', {'why': why, 'ts': time.time()})
            return {'state': 'refused', 'why': why}
        sid = str(uuid.uuid4())
        log = d / f'{kind}_session.jsonl'
        cwd = str(C.ROOT)
        if kind == 'build':
            cwd = packet['worktree']
            prompt = (f'You are the BUILDER of policy-loop cycle {exp_id}. Read {pk}. Implement the change in your working '
                      f'directory {cwd} only (a scratch worktree), as your definition says, and answer with ONE JSON '
                      'object as your final message. Never deploy, restart or run anything.')
            argv = ['timeout', str(BUILD_TIMEOUT_S), self.claude_bin, '-p', '--agent', self.agents[kind],
                    '--permission-mode', 'acceptEdits', '--disallowedTools', 'Bash', '--add-dir', str(d),
                    '--model', pol['model'], '--effort', pol['effort'], '--session-id', sid,
                    '--output-format', 'stream-json', '--verbose', prompt]
        else:
            prompt = (f'You are the {ROLE[kind]} of policy-loop cycle {exp_id} ({kind}). Read {pk}. Answer with ONE JSON '
                      'object as your final message, in the form your definition gives. Read only: never edit, deploy '
                      'or restart anything.')
            argv = ['timeout', str(self.timeout_s), self.claude_bin, '-p', '--agent', self.agents[kind],
                    '--add-dir', *READ_DIRS,
                    '--model', pol['model'], '--effort', pol['effort'], '--session-id', sid,
                    '--output-format', 'stream-json', '--verbose', prompt]
        RV.write_json_atomic(rec_path, {'kind': kind, 'backend': 'claude', 'requested_model': pol['model'],
                                        'requested_effort': pol['effort'], 'session_id': sid, 'started': time.time(),
                                        'log': str(log), 'argv': argv[:-1], 'budget_check': why})
        self.gov.charge_model_start(exp_id, kind, sid)
        with open(log, 'w') as f:
            self._popen(argv, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=cwd,
                        start_new_session=True)
        return {'state': 'started'}

    def collect(self, kind, exp_id):
        """The answer with its session record under '_session', or None while there is none."""
        if kind not in ANSWER:
            return super().collect(kind, exp_id)
        d = RV.packet_dir(exp_id)
        ans = d / ANSWER[kind]
        if not ans.exists() and self.backend == 'claude' and (d / f'{kind}_session.json').exists():
            rec = json.loads((d / f'{kind}_session.json').read_text())
            got = RV.parse_session_log(rec['log'])
            obj = extract_outer_json(got.get('result_text')) if got['ended'] and not got['is_error'] else None
            if isinstance(obj, dict):
                obj['_answer_source'] = 'the session\'s final message (copied by code)'
                RV.write_json_atomic(ans, obj)
            elif got['ended']:
                return {'_failed': True, '_why': 'the session ended without a JSON answer'
                        + (' (error)' if got['is_error'] else ''), '_session': self.session_meta(kind, exp_id)}
        if not ans.exists():
            return None
        try:
            a = json.loads(ans.read_text())
        except json.JSONDecodeError:
            return None
        a = dict(a)
        a['_session'] = self.session_meta(kind, exp_id, a)
        return a
