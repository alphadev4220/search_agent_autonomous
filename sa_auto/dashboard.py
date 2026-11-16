"""The report: what is running and why; what the latest completed experiment established; what changed in knowledge or
policy; what happens next; budget used and left; whether activation waits on evidence, resources or authorization.
Diagnostics (proposal counts, prediction accuracy, champion steps) are labelled as such; the objective is the best
PUBLISHED score under comparable budgets.
"""
import json
import time

from . import config as C
from . import bundles as B
from . import roles


def _ago(ts):
    return f'{(time.time() - ts) / 60:.0f} min ago' if ts else '-'


def report(store, gov):
    L = ['# sa_auto -- the autonomous improvement loop', '',
         f'Generated {time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime())}. ACTIVE: {C.is_active()}.']
    ok, why = gov.expensive_allowed('C')
    L.append(f'Expensive execution on C: {"ALLOWED" if ok else "DISABLED"} ({why}).')
    if gov.problems:
        L.append('Missing settings: ' + '; '.join(gov.problems))
    act = store.list_experiments(active_only=True)
    L += ['', '## What is running, and why']
    if not act:
        L.append('Nothing.')
    for e in act:
        r = e['rec']
        L.append(f'- `{e["id"]}` {e["state"]} ({r.get("mode")}, {r.get("role")}): {r["hypothesis"][:120]}'
                 + (f' -- waiting: {r["waiting"]}' if r.get('waiting') else ''))
    done = [e for e in store.list_experiments() if e['state'] in ('ACCEPT', 'REJECT', 'CONFIRM', 'CONTINUE', 'FAILED',
                                                                  'CANCELLED')]
    L += ['', '## The latest completed experiment']
    if done:
        e = max(done, key=lambda x: x['updated'])
        r = e['rec']
        ev = r.get('evidence') or {}
        L.append(f'- `{e["id"]}` -> **{e["state"]}** {_ago(e["updated"])}: {r.get("decision_reason") or r.get("failure")}')
        if ev:
            L.append(f'  - {ev.get("label")}')
            L.append(f'  - best {((ev.get("best") or {}).get("score"))} vs baseline {((ev.get("baseline") or {}).get("score"))}'
                     f' = {ev.get("best_minus_baseline")}; {ev.get("scored")} scored, {ev.get("failed")} failed; '
                     f'cost {ev.get("costs")}')
        L.append(f'  - next: {r.get("next_action")}')
    else:
        L.append('None yet.')
    L += ['', '## Knowledge and policy changes']
    vg = store.role_evidence(role='validated_gain')
    L.append(f'- validated_gain records: {len(vg)} (separate from the agent\'s operational "proven"; rules.json untouched)')
    for role in ('opening', 'restart', 'refinement', 'predictor'):
        try:
            s = roles.summary(store, role)
        except Exception:                                              # noqa: BLE001
            continue
        if s.get('n'):
            L.append(f'- {role}: {json.dumps(s, default=str)}')
    L += ['', '## Bundles and activation']
    pin = B.active_pin()
    L.append(f'- active bundle: {pin["bundle"][:12] if pin else "none (the running agent\'s own setup)"}')
    for b in store.bundles():
        if b['state'] in ('STAGED', 'AUTHORIZED'):
            wait = ('authorization' if b['state'] == 'STAGED' and b['rec'].get('review') else
                    'evidence / review' if b['state'] == 'STAGED' else 'the activation boundary')
            L.append(f'- `{b["id"][:12]}` {b["state"]}: waiting on {wait}')
    L += ['', '## Budget']
    for pool in ('C', 'replay', 'fake', 'live'):
        held = gov.holding(pool)
        used = store.spent(pool, 'alloc_hours', time.time() - 86400)
        if held or used:
            lim = gov.limits(pool).get('c_max_hours_per_day')
            L.append(f'- {pool}: {used:.2f} allocated-hours in 24 h (limit {lim}); held now: {len(held)}; '
                     f'engine s (scored/failed) {store.spent(pool, "engine_s_scored"):.0f}/'
                     f'{store.spent(pool, "engine_s_failed"):.0f}')
    L += ['', '## Model usage (policy: claude-opus-5-5, effort high, separate sessions for search / interpretation / review)']
    since = time.time() - 86400
    lim = (gov.profile or {}).get('limits', {}) if gov.profile else {}
    L.append(f'- sessions in 24 h: {store.spent("model", "sessions", since):.0f} (limit '
             f'{lim.get("model_sessions_per_day", "unset: sessions refused")}); cost ${store.spent("model", "cost_usd", since):.2f}'
             f' (limit {lim.get("model_cost_usd_per_day", "none set")}); tokens {store.spent("model", "tokens", since):.0f}')
    fb = []
    for e in store.list_experiments():
        for k, s in ((e['rec'].get('sessions') or {}).items()):
            if (s or {}).get('fallback'):
                fb.append(f'`{e["id"]}` {k}: requested {s.get("requested_model")}, actual {s.get("actual_models")}')
    L.append('- fallbacks (different conditions, never pooled with the policy model): ' + ('; '.join(fb) if fb else 'none'))
    L += ['', '## Success measures (the objective) and diagnostics',
          '- best PUBLISHED score under comparable budgets / gap to the strongest competitor / strict wins vs rank-1 ties: '
          'only from CONFIRMATION experiments (none ACCEPTed yet).' if not vg else
          f'- validated gains: {[v["rec"]["gain"] for v in vg]}',
          '- diagnostics only: proposal counts, prediction accuracy, champion steps.']
    return '\n'.join(L) + '\n'
