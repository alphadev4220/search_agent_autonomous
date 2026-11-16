"""Contextual knowledge with provenance and AVAILABILITY.

Every observation is stored with: the round, a name, its availability class, the time it became available, its source
and a content hash.
    PRE_SEARCH     the BAM profile, donor / source information, permitted bounds, loaded versions
    DURING_SEARCH  the reconstructed (recovered) truth, observed class counts, completed configs, remaining time
    POST_REVEAL    the published truth, the actual target count, competitor metrics, rank
A View is what ONE decision may see. A live or confirmation-mode view admits PRE_SEARCH and DURING_SEARCH only, and only
what was available at its as_of time; asking it for anything else raises Unavailable / Leakage. Published information of
the current round can therefore never become an input of a simulated live decision.
"""
import math

AVAIL = ('PRE_SEARCH', 'DURING_SEARCH', 'POST_REVEAL')
LIVE_MODES = ('LIVE', 'CONFIRMATION')


class Unavailable(KeyError):
    pass


class Leakage(PermissionError):
    pass


def record(store, round_key, name, availability, available_at, source, value, sha=None):
    if availability not in AVAIL:
        raise ValueError(availability)
    return store.put_observation(round_key, name, availability, available_at, source, value, sha)


class View:
    def __init__(self, store, round_key, mode, as_of):
        self.store, self.round_key, self.mode, self.as_of = store, round_key, mode, float(as_of)
        self.allowed = ('PRE_SEARCH', 'DURING_SEARCH') if mode in LIVE_MODES else AVAIL
        self.reads = []                                    # provenance of every value a decision used

    def get(self, name):
        rows = [o for o in self.store.observations(self.round_key) if o['name'] == name]
        if not rows:
            raise Unavailable(f'{name}: not recorded for {self.round_key}')
        for o in rows:
            if o['availability'] not in self.allowed:
                raise Leakage(f'{name} is {o["availability"]}: a {self.mode} decision may not read it')
        ok = [o for o in rows if o['available_at'] <= self.as_of]
        if not ok:
            raise Unavailable(f'{name}: not yet available at {self.as_of}')
        o = ok[-1]
        self.reads.append({'name': name, 'availability': o['availability'], 'available_at': o['available_at'],
                           'source': o['source'], 'sha256': o['sha256']})
        return o['value']

    def snapshot(self, expected_names=()):
        obs = self.store.observations(self.round_key, availability=self.allowed, as_of=self.as_of)
        snap = {}
        for o in obs:
            snap[o['name']] = o['value']
        missing = [n for n in expected_names if n not in snap]
        return {'round_key': self.round_key, 'mode': self.mode, 'as_of': self.as_of, 'values': snap,
                'missing': missing, 'availability_admitted': list(self.allowed)}


#: the PRE_SEARCH features retrieval compares, with their scales (a missing feature is reported, never imputed)
FEATURES = (('depth_median', 10.0), ('reads_per_start', 5.0), ('clip_frac', 0.02), ('bq_max', 5.0), ('read_len', 50.0),
            ('germ_indel_per_mb', 50.0), ('germ_snp_per_mb', 300.0))


def retrieve(current, past, k=8):
    """Nearest past rounds to `current` (dict of PRE_SEARCH features), WINS AND LOSSES alike.

    past: [{'round_key', 'features': {...}, 'outcome': {'rank', 'gap', ...}, 'revealed_at', 'config'?}]
    Only rounds revealed before current['as_of'] are eligible. Each hit says how many features it was compared on and
    which were missing. Similar reads do not identify the winning settings: hits are evidence, not answers."""
    out = []
    for p in past:
        if p.get('revealed_at') is not None and current.get('as_of') is not None and \
                float(p['revealed_at']) > float(current['as_of']):
            continue
        used, sq, miss = 0, 0.0, []
        for f, sc in FEATURES:
            a, b = (current.get('features') or {}).get(f), (p.get('features') or {}).get(f)
            if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                sq += ((float(a) - float(b)) / sc) ** 2
                used += 1
            else:
                miss.append(f)
        if used == 0:
            continue
        out.append({'round_key': p['round_key'], 'distance': math.sqrt(sq / used), 'features_used': used,
                    'features_missing': miss, 'outcome': p.get('outcome'), 'won': (p.get('outcome') or {}).get('rank') == 1,
                    'config': p.get('config')})
    out.sort(key=lambda h: (h['distance'], -h['features_used']))
    return out[:k]
