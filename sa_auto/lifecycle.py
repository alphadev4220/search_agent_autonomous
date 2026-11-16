"""The persisted state machines: experiments and generator bundles. Code owns every transition.

EXPERIMENT
    QUESTION -> PLANNED -> WAIT_RESOURCE -> RESERVED -> RUNNING -> VALIDATING -> REVIEWING
             -> CONTINUE | CONFIRM | ACCEPT | REJECT              (decision states; CONTINUE / CONFIRM spawn a follow-up)
    side states: PAUSED (by a human or the governor), RETRY_WAIT (bounded back-off), FAILED, CANCELLED

BUNDLE (an immutable generator / rules / policy package)
    STAGED -> AUTHORIZED -> ACTIVE -> OBSERVED -> KEEP | ROLLBACK
"""

EXP_STATES = ('QUESTION', 'PLANNED', 'WAIT_RESOURCE', 'RESERVED', 'RUNNING', 'VALIDATING', 'REVIEWING',
              'CONTINUE', 'CONFIRM', 'ACCEPT', 'REJECT', 'PAUSED', 'RETRY_WAIT', 'FAILED', 'CANCELLED')
DECISIONS = ('CONTINUE', 'CONFIRM', 'ACCEPT', 'REJECT')
TERMINAL = frozenset(DECISIONS + ('FAILED', 'CANCELLED'))
#: states in which the experiment may hold a reservation
HOLDING = frozenset(('RESERVED', 'RUNNING', 'VALIDATING'))

_FWD = {
    'QUESTION': {'PLANNED'},
    'PLANNED': {'WAIT_RESOURCE'},
    'WAIT_RESOURCE': {'RESERVED'},
    'RESERVED': {'RUNNING'},
    'RUNNING': {'VALIDATING', 'WAIT_RESOURCE'},   # WAIT_RESOURCE: drained for priority work -> requeued, same plan
    'VALIDATING': {'REVIEWING'},
    'REVIEWING': set(DECISIONS),
}
#: every non-terminal state may pause, fail or be cancelled; RETRY_WAIT returns to the state it left
_SIDE = {'PAUSED', 'FAILED', 'CANCELLED'}
_RETRYABLE_FROM = {'RESERVED', 'RUNNING', 'VALIDATING', 'REVIEWING'}


def allowed(frm, to, resume_to=None):
    """True when frm -> to is a legal transition. resume_to: where a PAUSED / RETRY_WAIT experiment came from."""
    if frm in TERMINAL:
        return False
    if to in _SIDE:
        return frm != to
    if to == 'RETRY_WAIT':
        return frm in _RETRYABLE_FROM
    if frm in ('PAUSED', 'RETRY_WAIT'):
        return to == resume_to
    return to in _FWD.get(frm, set())


BUNDLE_STATES = ('STAGED', 'AUTHORIZED', 'ACTIVE', 'OBSERVED', 'KEEP', 'ROLLBACK')
_BFWD = {'STAGED': {'AUTHORIZED', 'ROLLBACK'}, 'AUTHORIZED': {'ACTIVE', 'ROLLBACK'}, 'ACTIVE': {'OBSERVED', 'ROLLBACK'},
         'OBSERVED': {'KEEP', 'ROLLBACK'}, 'KEEP': {'ROLLBACK'}, 'ROLLBACK': set()}


def bundle_allowed(frm, to):
    return to in _BFWD.get(frm, set())
