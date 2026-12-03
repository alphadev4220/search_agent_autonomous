"""C BUDGET (Boris 2026-12-03: "Enforce C's budget at launch ... The replay checks C's load before launch, but it bypasses
the shared budget reservation. Route both replays and builder tests through the governor."): every policy-loop job on C
-- a replay experiment, a build's test suites -- first holds a reservation from sa_auto's governor (the one budget the
whole system shares: one experiment on C at a time, the daily hours, C's priority load and the other agent's tests), sized
within the profile's c_max_hours_per_experiment, and releases it when the job ends (the hours held are charged)."""
ARM_OVERHEAD_MIN = 6.0           # per replay arm: preparing, starting and fetching around its wall time


class CBudget:
    def __init__(self, gov=None, adapter=None):
        if gov is None:
            from ..governor import Governor
            from ..store import Store
            gov = Governor(Store())
        if adapter is None:
            from ..adapters.ctest import CTestAdapter
            adapter = CTestAdapter()
        self.gov, self.adapter = gov, adapter

    def per_experiment_hours(self):
        lim = self.gov.limits('C') or {}
        try:
            return float(lim.get('c_max_hours_per_experiment') or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def holds(self, exp_id):
        return any(h.get('exp_id') == exp_id for h in self.gov.holding('C'))

    def reserve(self, exp_id, hours, cpu_threads, ram_gb=48.0):
        """(reservation id, why) or (None, why): over the per-experiment hours is refused before the governor is asked."""
        cap = self.per_experiment_hours()
        if cap and hours > cap + 1e-9:
            return None, f'{hours:.2f} h asked is over the per-experiment limit {cap:g} h'
        exp = {'id': exp_id, 'rec': {'plan': {'resources': {'hours': round(float(hours), 3),
                                                            'cpu_threads': int(cpu_threads), 'ram_gb': float(ram_gb)}}}}
        return self.gov.try_reserve(exp, self.adapter)

    def release(self, exp_id, why):
        return self.gov.release(exp_id, why)


def screen_rounds_that_fit(cap_hours, wall_min, arms=2, wanted=3):
    """How many rounds of an arms-per-round C comparison fit in one experiment's hours (at least 1)."""
    if not cap_hours:
        return wanted
    per_round = arms * (float(wall_min) + ARM_OVERHEAD_MIN) / 60.0
    return max(1, min(int(wanted), int(cap_hours // per_round)))


def replay_hours(n_arms, wall_min):
    return n_arms * (float(wall_min) + ARM_OVERHEAD_MIN) / 60.0
