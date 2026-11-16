"""Immutable, versioned generator / rules / policy BUNDLES and their activation lifecycle.

    STAGED -> AUTHORIZED -> ACTIVE -> OBSERVED -> KEEP | ROLLBACK

* A bundle is a content-addressed directory bundles/<sha256>/ (files copied in, made read-only, a manifest of their
  hashes). The id IS the content hash: a mutable scratch script can never be what is active.
* Staging records the supporting experiments, the independent review, the previous bundle and the rollback conditions.
* AUTHORIZED needs an authorization record (scope 'activate_bundle') for THIS bundle by a human, or a STANDING
  authorization whose scope covers it. Code never creates authorizations on its own behalf.
* Changing the opening generator changes live search without any miner code change: it is an activation like any other.
* Activation is pinned: state/active_bundle.json names the bundle; every experiment pins the bundle it ran with. While a
  controlled comparison is pinned to the current bundle, a new activation is QUEUED (or, if forced, the comparison is
  marked CONFOUNDED). Rollback restores the previous pin.
* What activation would change in the running agent (e.g. `sa_open.py set --cmd <bundle>/generator.py`) is written as
  an instruction, not executed, until the system is ACTIVE and a standing authorization covers it.
"""
import hashlib
import json
import os
import shutil
import stat
import time
from pathlib import Path

from . import config as C


def _sha_tree(files):
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(name.encode() + b'\0' + hashlib.sha256(Path(files[name]).read_bytes()).hexdigest().encode() + b'\n')
    return h.hexdigest()


def create(store, files, kind, entrypoint=None, supporting=(), review=None, previous=None, rollback_conditions=None):
    """files: {name inside the bundle: source path}. Returns the bundle id (content hash); idempotent."""
    bid = _sha_tree(files)
    d = C.BUNDLES / bid
    if not d.exists():
        tmp = C.BUNDLES / f'.{bid}.tmp'
        if tmp.exists():
            shutil.rmtree(tmp)
        tmp.mkdir(parents=True)
        for name, src in files.items():
            (tmp / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, tmp / name)
            os.chmod(tmp / name, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        man = {'id': bid, 'kind': kind, 'entrypoint': entrypoint, 'created': time.time(),
               'files': {n: hashlib.sha256(Path(src).read_bytes()).hexdigest() for n, src in files.items()}}
        (tmp / 'MANIFEST.json').write_text(json.dumps(man, indent=1, sort_keys=True))
        os.replace(tmp, d)
    verify(bid)
    store.put_bundle(bid, {'kind': kind, 'entrypoint': entrypoint, 'supporting': list(supporting), 'review': review,
                           'rollback_conditions': rollback_conditions or [], 'path': str(d)}, previous=previous)
    return bid


def verify(bid):
    """The bundle on disk still hashes to its id (raises otherwise)."""
    d = C.BUNDLES / bid
    man = json.loads((d / 'MANIFEST.json').read_text())
    files = {n: str(d / n) for n in man['files']}
    if _sha_tree(files) != bid:
        raise RuntimeError(f'bundle {bid[:12]} was modified on disk')
    return True


def authorize(store, bid, actor='controller'):
    """STAGED -> AUTHORIZED when an applicable authorization exists. Returns (ok, why)."""
    b = store.get_bundle(bid)
    if b is None:
        raise KeyError(bid)
    if not b['rec'].get('review') or b['rec']['review'].get('recommendation') not in ('ACCEPT',):
        return False, 'no independent review recommending ACCEPT'
    auths = [a for a in store.authorizations(scope='activate_bundle', subject=bid)
             if a['subject'] == bid or (a['standing'] and _standing_covers(a, b))]
    if not auths:
        return False, 'no applicable authorization: a human records one (cli authorize) or a standing one must cover it'
    a = auths[0]
    store.bundle_transition(bid, 'AUTHORIZED', actor, f'authorization {a["id"]} by {a["by_whom"]}: {a["ref"]}',
                            patch={'authorization': {'id': a['id'], 'by': a['by_whom'], 'ref': a['ref'],
                                                     'standing': bool(a['standing'])}})
    return True, f'authorized by {a["by_whom"]} ({a["ref"]})'


def _standing_covers(a, b):
    kinds = (a['rec'] or {}).get('kinds')
    return bool(kinds) and b['rec'].get('kind') in kinds


def active_pin():
    p = C.STATE / 'active_bundle.json'
    return json.loads(p.read_text()) if p.exists() else None


def _write_pin(bid, previous, boundary):
    p = C.STATE / 'active_bundle.json'
    tmp = p.with_suffix('.tmp')
    tmp.write_text(json.dumps({'bundle': bid, 'previous': previous, 'boundary': boundary, 'ts': time.time()}))
    os.replace(tmp, p)


def controlled_comparisons_pinned(store, bid):
    return [e for e in store.list_experiments(active_only=True)
            if (e['rec'].get('plan') or {}).get('controlled') and (e['rec'].get('plan') or {}).get('bundle_id') == bid]


def activate(store, bid, boundary, actor='controller', force=False):
    """AUTHORIZED -> ACTIVE at `boundary` (e.g. 'after the next round submission'). Returns (state, why)."""
    verify(bid)
    b = store.get_bundle(bid)
    if b['state'] != 'AUTHORIZED':
        return 'REFUSED', f'bundle is {b["state"]}, not AUTHORIZED'
    cur = active_pin()
    if cur:
        pinned = controlled_comparisons_pinned(store, cur['bundle'])
        if pinned and not force:
            return 'QUEUED', (f'{len(pinned)} controlled comparison(s) pinned to {cur["bundle"][:12]} are running '
                              f'({", ".join(e["id"] for e in pinned)}): activation waits for them')
        for e in pinned:
            store.update_rec(e['id'], {'confounded': f'bundle changed to {bid[:12]} during the comparison'})
    store.bundle_transition(bid, 'ACTIVE', actor, f'activated at {boundary}',
                            patch={'activated_at': time.time(), 'boundary': boundary,
                                   'previous_active': cur['bundle'] if cur else None})
    _write_pin(bid, cur['bundle'] if cur else None, boundary)
    return 'ACTIVE', 'pinned'


def rollback(store, bid, why, actor='controller'):
    b = store.get_bundle(bid)
    store.bundle_transition(bid, 'ROLLBACK', actor, why)
    cur = active_pin()
    if cur and cur['bundle'] == bid:
        prev = b['rec'].get('previous_active')
        if prev:
            _write_pin(prev, None, f'rollback of {bid[:12]}: {why}')
        else:
            (C.STATE / 'active_bundle.json').unlink()
    return True


def activation_instruction(bid):
    """What activating this bundle would change in the running agent (not executed here)."""
    d = C.BUNDLES / bid
    man = json.loads((d / 'MANIFEST.json').read_text())
    if man.get('kind') == 'opening_generator':
        return (f'/mnt/work/venv/bin/python /mnt/work/search_agent/tools/sa_open.py set --cmd '
                f'"{d / man["entrypoint"]}"   # takes effect at the next round start; rollback = set the previous cmd')
    return f'no live hook for bundle kind {man.get("kind")}'
