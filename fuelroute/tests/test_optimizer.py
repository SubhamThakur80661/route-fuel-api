"""Optimizer tests: hand-computed cases + brute-force optimality checks."""
import random
import unittest

from fuelroute.services.optimizer import (
    Candidate,
    InfeasibleRoute,
    plan_fuel_stops,
)


def cand(mile, price, detour=0.0, name=None):
    return Candidate(
        station_id=name or f"s{mile}",
        name=name or f"Station {mile}",
        city="Testville",
        state="TS",
        price=price,
        mile=mile,
        detour_miles=detour,
    )


class HandComputedCases(unittest.TestCase):
    def test_no_stop_needed_within_one_tank(self):
        plan = plan_fuel_stops([cand(200, 3.0)], total_miles=400)
        self.assertEqual(plan.stops, [])
        self.assertEqual(plan.total_cost, 0.0)
        # 50 gal start - 40 gal burned = 10 gal left.
        self.assertAlmostEqual(plan.arrival_fuel_gallons, 10.0)

    def test_exact_range_route_needs_no_stop(self):
        # A route of exactly one tank range (500 mi) is drivable on the
        # starting tank alone: no stop, arrive with 0 gallons.
        plan = plan_fuel_stops([cand(250, 3.0)], total_miles=500)
        self.assertEqual(plan.stops, [])
        self.assertEqual(plan.total_cost, 0.0)
        self.assertAlmostEqual(plan.arrival_fuel_gallons, 0.0)
        # Same with no candidate stations at all.
        plan = plan_fuel_stops([], total_miles=500)
        self.assertEqual(plan.stops, [])
        self.assertAlmostEqual(plan.arrival_fuel_gallons, 0.0)

    def test_single_stop_buys_exactly_enough(self):
        # Start full (50 gal): reach mile 450 with 5 gal left, buy 40 gal
        # to cover the remaining 450 miles, arrive empty.
        plan = plan_fuel_stops([cand(450, 3.0)], total_miles=900)
        self.assertEqual(len(plan.stops), 1)
        self.assertAlmostEqual(plan.stops[0].gallons_bought, 40.0)
        self.assertAlmostEqual(plan.total_cost, 120.0)
        self.assertAlmostEqual(plan.arrival_fuel_gallons, 0.0)

    def test_buys_minimum_before_cheaper_station(self):
        plan = plan_fuel_stops([cand(300, 4.0), cand(600, 3.0)], total_miles=900)
        self.assertEqual(len(plan.stops), 2)
        self.assertAlmostEqual(plan.stops[0].gallons_bought, 10.0)
        self.assertAlmostEqual(plan.stops[1].gallons_bought, 30.0)
        self.assertAlmostEqual(plan.total_cost, 130.0)

    def test_fills_up_when_nothing_cheaper_reachable(self):
        plan = plan_fuel_stops([cand(300, 3.0), cand(600, 4.0)], total_miles=900)
        self.assertAlmostEqual(plan.stops[0].gallons_bought, 30.0)
        self.assertAlmostEqual(plan.total_cost, 130.0)

    def test_skips_expensive_station_when_cheaper_reachable(self):
        # Station at 200 is pricey; the start tank can reach the cheap one
        # at 450 directly, so the expensive stop must not be used.
        plan = plan_fuel_stops(
            [cand(200, 5.0), cand(450, 3.0)], total_miles=900
        )
        self.assertEqual([s.candidate.mile for s in plan.stops], [450])
        self.assertAlmostEqual(plan.total_cost, 120.0)

    def test_infeasible_gap_raises(self):
        with self.assertRaises(InfeasibleRoute):
            plan_fuel_stops([cand(300, 3.0)], total_miles=1200)

    def test_useless_station_does_not_block_feasible_route(self):
        # Station at 460 has a 200-mile detour (unreachable); the route is
        # still feasible via the station at 400. Must not raise.
        plan = plan_fuel_stops(
            [cand(400, 3.0), cand(460, 2.9, detour=200.0)], total_miles=800
        )
        self.assertEqual([s.candidate.mile for s in plan.stops], [400])

    def test_detour_burns_fuel_and_counts_in_miles(self):
        plan = plan_fuel_stops([cand(450, 3.0, detour=20.0)], total_miles=900)
        self.assertAlmostEqual(plan.miles_driven, 920.0)
        self.assertAlmostEqual(plan.stops[0].gallons_bought, 42.0)
        self.assertAlmostEqual(plan.total_cost, 126.0)

    def test_zero_buy_stop_incurs_no_detour(self):
        # Two stations; the optimal plan buys only at the cheap one at 450.
        # The station at 480 (expensive, big detour) must not be "visited".
        plan = plan_fuel_stops(
            [cand(450, 3.0), cand(480, 4.5, detour=30.0)], total_miles=900
        )
        self.assertEqual([s.candidate.mile for s in plan.stops], [450])
        self.assertAlmostEqual(plan.miles_driven, 900.0)


def brute_force_cost(cands, total_miles, range_miles, mpg, step=0.25):
    """Near-exact optimum via DP over discretized fuel (0.25-gal steps).

    Physics identical to the optimizer: a plan is a sequence of *purchase
    stops*; the leg between consecutive purchase stops is the route gap
    plus half of each endpoint's round-trip detour. State (i, f): arrived
    at purchase stop i with f*step gallons. Action: choose the next
    purchase stop j and a purchase at i (≥1 step at stations, 0 at the
    start), drive the leg, arrive with the remainder (floored to the
    grid, so the DP never overstates fuel — its optimum is an upper
    bound on the true continuous optimum).
    Returns min cost, or None if infeasible.
    """
    import math

    tank = range_miles / mpg
    nodes = [(0.0, 0.0, None)] + [(c.mile, c.detour_miles, c.price) for c in cands] + [
        (total_miles, 0.0, None)
    ]
    n = len(nodes)
    max_steps = int(round(tank / step))

    def leg(i, j):
        return (nodes[j][0] - nodes[i][0]) + nodes[i][1] / 2 + nodes[j][1] / 2

    INF = float("inf")
    dp = [[INF] * (max_steps + 1) for _ in range(n)]
    dp[0][max_steps] = 0.0  # start with a full tank
    for i in range(n - 1):
        for f in range(max_steps + 1):
            base = dp[i][f]
            if base == INF:
                continue
            fuel = f * step
            buy_options = [0] if i == 0 else range(1, max_steps - f + 1)
            for b in buy_options:
                depart_fuel = fuel + b * step
                buy_cost = b * step * nodes[i][2] if nodes[i][2] else 0.0
                for j in range(i + 1, n):
                    d = leg(i, j)
                    if d > range_miles + 1e-9:
                        break
                    need = d / mpg
                    if depart_fuel + 1e-9 < need:
                        continue
                    f2 = int(math.floor((depart_fuel - need) / step + 1e-9))
                    if 0 <= f2 <= max_steps and base + buy_cost < dp[j][f2]:
                        dp[j][f2] = base + buy_cost
    best = min(dp[n - 1])
    return None if best == INF else best


class BruteForceComparison(unittest.TestCase):
    def test_optimizer_matches_brute_force_on_random_cases(self):
        rng = random.Random(20261206)
        checked = 0
        for trial in range(300):
            n = rng.randint(1, 7)
            miles = sorted(rng.sample(range(60, 1400, 20), n))
            cands = [
                cand(m, round(rng.uniform(2.6, 5.5), 2),
                     detour=rng.choice([0.0, 0.0, 4.0, 10.0, 20.0]))
                for m in miles
            ]
            total = miles[-1] + rng.choice([100, 200, 300, 400])
            brute = brute_force_cost(cands, total, 500.0, 10.0)
            try:
                plan = plan_fuel_stops(cands, total, 500.0, 10.0)
            except InfeasibleRoute:
                self.assertIsNone(brute, f"trial {trial}: optimizer infeasible, brute={brute}")
                continue
            self.assertIsNotNone(brute, f"trial {trial}: brute infeasible, optimizer ok")
            # The optimizer DP (0.1-gal grid) must be at least as good as
            # the brute-force DP (0.25-gal grid, floored arrivals — an
            # upper bound on the true optimum), and within accumulated
            # discretization slack of it.
            self.assertLessEqual(plan.total_cost, brute + 1e-6,
                                 f"trial {trial}: optimizer {plan.total_cost} > brute {brute}")
            self.assertLessEqual(brute - plan.total_cost, 4.0,
                                 f"trial {trial}: brute {brute} far above optimizer {plan.total_cost}")
            # Feasibility invariants.
            self.assertGreaterEqual(plan.arrival_fuel_gallons, -1e-9)
            for s in plan.stops:
                self.assertGreater(s.gallons_bought, 0)
            checked += 1
        self.assertGreater(checked, 100)


class TotalsReconciliation(unittest.TestCase):
    """Simulated totals must reconcile exactly on every plan."""

    def assert_reconciles(self, plan, range_miles=500.0, mpg=10.0):
        tank = range_miles / mpg
        self.assertAlmostEqual(
            tank + plan.gallons_purchased - plan.gallons_consumed,
            plan.arrival_fuel_gallons, places=6)
        self.assertAlmostEqual(
            sum(s.cost for s in plan.stops), plan.total_cost, places=6)
        self.assertAlmostEqual(
            sum(s.gallons_bought for s in plan.stops),
            plan.gallons_purchased, places=6)
        self.assertAlmostEqual(
            plan.miles_driven / mpg, plan.gallons_consumed, places=6)
        self.assertGreaterEqual(plan.arrival_fuel_gallons, -1e-9)
        for s in plan.stops:
            # Never overflow the tank at the pumps; never arrive dry there.
            self.assertLessEqual(
                s.arrival_fuel_gallons + s.gallons_bought, tank + 1e-9)
            self.assertGreaterEqual(s.arrival_fuel_gallons, -1e-9)

    def test_reconciles_on_hand_cases(self):
        self.assert_reconciles(plan_fuel_stops([cand(450, 3.0)], 900))
        self.assert_reconciles(
            plan_fuel_stops([cand(300, 4.0), cand(600, 3.0)], 900))
        self.assert_reconciles(
            plan_fuel_stops([cand(450, 3.0, detour=20.0)], 900))
        self.assert_reconciles(plan_fuel_stops([cand(200, 3.0)], 400))

    def test_reconciles_on_random_cases(self):
        rng = random.Random(777)
        for _trial in range(200):
            n = rng.randint(1, 8)
            miles = sorted(rng.sample(range(60, 1600, 20), n))
            cands = [
                cand(m, round(rng.uniform(2.6, 5.5), 2),
                     detour=rng.choice([0.0, 4.0, 10.0, 20.0]))
                for m in miles
            ]
            total = miles[-1] + rng.choice([100, 200, 300])
            try:
                plan = plan_fuel_stops(cands, total, 500.0, 10.0)
            except InfeasibleRoute:
                continue
            self.assert_reconciles(plan)


class GridFloor(unittest.TestCase):
    def test_mpg3_grid_never_exceeds_tank(self):
        # mpg=3 -> tank 166.67 gal. A round()-based grid at 0.1-gal steps
        # would top out at 166.7 gal (above capacity); the floored,
        # scaled grid must keep every pump level within the tank.
        plan = plan_fuel_stops([cand(450, 3.0)], 900, range_miles=500.0, mpg=3.0)
        tank = 500.0 / 3.0
        self.assertEqual(len(plan.stops), 1)
        # Burn 150 gal to mile 450, buy 133.33 gal, arrive empty.
        self.assertAlmostEqual(plan.stops[0].gallons_bought, 400.0 / 3.0, delta=1.0)
        self.assertLessEqual(
            plan.stops[0].arrival_fuel_gallons + plan.stops[0].gallons_bought,
            tank + 1e-9)
        self.assertAlmostEqual(
            tank + plan.gallons_purchased - plan.gallons_consumed,
            plan.arrival_fuel_gallons, places=6)

    def test_mpg3_random_cases_stay_within_tank(self):
        rng = random.Random(31337)
        tank = 500.0 / 3.0
        checked = 0
        for _trial in range(100):
            n = rng.randint(1, 6)
            miles = sorted(rng.sample(range(60, 1400, 20), n))
            cands = [
                cand(m, round(rng.uniform(2.6, 5.5), 2),
                     detour=rng.choice([0.0, 6.0, 15.0]))
                for m in miles
            ]
            total = miles[-1] + rng.choice([100, 200, 300])
            try:
                plan = plan_fuel_stops(cands, total, 500.0, 3.0)
            except InfeasibleRoute:
                continue
            for s in plan.stops:
                self.assertLessEqual(
                    s.arrival_fuel_gallons + s.gallons_bought, tank + 1e-9)
            self.assertGreaterEqual(plan.arrival_fuel_gallons, -1e-9)
            checked += 1
        self.assertGreater(checked, 20)


class PartialStartAndReserve(unittest.TestCase):
    def test_partial_start_forces_stops_full_tank_would_skip(self):
        # 450 mi route, tank 50 gal: a full tank needs no stop. Starting
        # with 20 gal (200 mi of range) forces two stops: top up at the
        # pricey station (mile 190) just enough to reach the cheaper
        # one (mile 300), then buy the rest there.
        cands = [cand(190, 4.0), cand(300, 3.0)]
        full = plan_fuel_stops(cands, total_miles=450)
        self.assertEqual(full.stops, [])
        plan = plan_fuel_stops(cands, total_miles=450,
                               initial_fuel_gallons=20.0)
        self.assertEqual(len(plan.stops), 2)
        self.assertAlmostEqual(plan.stops[0].gallons_bought, 10.0)
        self.assertAlmostEqual(plan.stops[1].gallons_bought, 15.0)
        self.assertAlmostEqual(plan.total_cost, 85.0)
        self.assertAlmostEqual(plan.arrival_fuel_gallons, 0.0)
        # Reconciliation uses the initial fuel, not a full tank.
        self.assertAlmostEqual(
            20.0 + plan.gallons_purchased - plan.gallons_consumed,
            plan.arrival_fuel_gallons, places=6)

    def test_zero_start_with_station_at_mile_zero(self):
        # No fuel on board, but a station at the start point itself.
        # It is also the cheapest station, so the plan buys all 30 gal
        # there and skips the pricier mile-200 station entirely.
        plan = plan_fuel_stops(
            [cand(0, 3.0), cand(200, 4.0)], total_miles=300,
            initial_fuel_gallons=0.0)
        self.assertEqual(len(plan.stops), 1)
        self.assertAlmostEqual(plan.stops[0].gallons_bought, 30.0)
        self.assertAlmostEqual(plan.total_cost, 90.0)

    def test_zero_start_without_start_station_is_infeasible(self):
        with self.assertRaises(InfeasibleRoute):
            plan_fuel_stops([cand(50, 3.0)], total_miles=300,
                            initial_fuel_gallons=0.0)

    def test_zero_start_cannot_reach_offroute_station_at_mile_zero(self):
        # A mile-0 station with a detour still needs fuel to reach its
        # pumps; with an empty tank it is unreachable.
        with self.assertRaises(InfeasibleRoute):
            plan_fuel_stops([cand(0, 3.0, detour=4.0)], total_miles=300,
                            initial_fuel_gallons=0.0)

    def test_arrival_reserve_forces_purchase(self):
        # 450 mi on a full tank arrives with 5 gal; a 10-gal reserve
        # forces a 5-gal purchase at the mile-200 station.
        plan = plan_fuel_stops([cand(200, 3.0)], total_miles=450,
                               arrival_reserve_gallons=10.0)
        self.assertEqual(len(plan.stops), 1)
        self.assertAlmostEqual(plan.stops[0].gallons_bought, 5.0)
        self.assertAlmostEqual(plan.total_cost, 15.0)
        self.assertGreaterEqual(plan.arrival_fuel_gallons, 10.0 - 1e-9)

    def test_arrival_reserve_infeasible_without_stations(self):
        with self.assertRaises(InfeasibleRoute):
            plan_fuel_stops([], total_miles=500,
                            arrival_reserve_gallons=5.0)

    def test_reserve_respected_on_random_cases(self):
        rng = random.Random(4242)
        checked = 0
        for _trial in range(100):
            n = rng.randint(1, 6)
            miles = sorted(rng.sample(range(60, 1400, 20), n))
            cands = [
                cand(m, round(rng.uniform(2.6, 5.5), 2),
                     detour=rng.choice([0.0, 6.0, 15.0]))
                for m in miles
            ]
            total = miles[-1] + rng.choice([100, 200, 300])
            initial = rng.choice([0.0, 10.0, 25.0, 50.0])
            if initial == 0.0:
                cands = [cand(0, 3.2)] + cands
            reserve = rng.choice([0.0, 3.0, 7.5])
            try:
                plan = plan_fuel_stops(
                    cands, total, 500.0, 10.0,
                    initial_fuel_gallons=initial,
                    arrival_reserve_gallons=reserve)
            except InfeasibleRoute:
                continue
            self.assertGreaterEqual(
                plan.arrival_fuel_gallons, reserve - 1e-9)
            self.assertAlmostEqual(
                initial + plan.gallons_purchased - plan.gallons_consumed,
                plan.arrival_fuel_gallons, places=6)
            checked += 1
        self.assertGreater(checked, 20)

    def test_invalid_initial_or_reserve_rejected(self):
        with self.assertRaises(ValueError):
            plan_fuel_stops([], total_miles=100, initial_fuel_gallons=51.0)
        with self.assertRaises(ValueError):
            plan_fuel_stops([], total_miles=100,
                            arrival_reserve_gallons=51.0)


if __name__ == "__main__":
    unittest.main()
