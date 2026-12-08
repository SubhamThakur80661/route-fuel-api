"""Optimizer tests: hand-computed cases + brute-force optimality checks."""
import random
import unittest

from fuelroute.services.optimizer import (
    Candidate,
    InfeasibleRoute,
    plan_fuel_stops,
    simulate_fillup,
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


def _seattle_candidates():
    """Candidates reproducing the live Seattle->Denver plan stops.

    (mile, price, detour) from samples/seattle-denver.json; the
    optimal plan buys 22.98/4.08/2.05/17.99/20.92/13.02 gal at these.
    """
    rows = [
        (229.6, 3.239, 0.39), (269.9, 3.259, 0.59), (356.4, 3.4257, 0.24),
        (788.4, 3.3257, 3.07), (966.0, 3.199, 1.41), (1173.6, 3.079, 1.86),
    ]
    return [cand(mile, price, detour, name=f"sea{i}")
            for i, (mile, price, detour) in enumerate(rows)]


class SavingsBaselineTests(unittest.TestCase):
    """Like-for-like savings: fill-up baseline + leftover credit."""

    def test_seattle_fillup_baseline_spend(self):
        # Filling to full at the same stops costs $383.67 and arrives
        # with 36.99 gal still in the tank (audit-verified figures).
        spend, arrival = simulate_fillup(
            _seattle_candidates(), 1302.84, 500, 10, 50.0)
        self.assertAlmostEqual(spend, 383.67, delta=0.05)
        self.assertAlmostEqual(arrival, 36.99, delta=0.05)

    def test_seattle_like_for_like_saving(self):
        plan = plan_fuel_stops(_seattle_candidates(), 1302.84, 500, 10)
        self.assertAlmostEqual(plan.total_cost, 261.59, delta=0.05)
        purchased = sum(s.gallons_bought for s in plan.stops)
        unit = plan.total_cost / purchased
        baseline_spend, baseline_arrival = simulate_fillup(
            [s.candidate for s in plan.stops], 1302.84, 500, 10, 50.0)
        baseline_net = baseline_spend - baseline_arrival * unit
        optimal_net = plan.total_cost - plan.arrival_fuel_gallons * unit
        saving = baseline_net - optimal_net
        # Spend-only saving is $122.08, but the fill-up plan arrives
        # holding $119.39 of fuel; like-for-like saving is ~$2.69.
        self.assertAlmostEqual(baseline_spend - plan.total_cost, 122.08,
                               delta=0.05)
        self.assertAlmostEqual(saving, 2.69, delta=0.05)
        self.assertAlmostEqual(saving / baseline_net * 100, 1.0, delta=0.2)

    def test_reverse_route_savings_consistent(self):
        # Mirrored synthetic corridor: same stations, opposite
        # direction. Like-for-like savings % must agree within a
        # sane band (the old spend-only baseline disagreed wildly).
        forward = [
            cand(150, 3.60, 0.4, name="f0"),
            cand(320, 2.90, 0.8, name="f1"),
            cand(480, 3.40, 0.3, name="f2"),
            cand(650, 3.10, 1.2, name="f3"),
            cand(820, 3.80, 0.5, name="f4"),
        ]
        total = 900.0
        backward = [
            cand(total - c.mile, c.price, c.detour_miles, name=c.station_id)
            for c in reversed(forward)
        ]

        def saving_pct(candidates):
            plan = plan_fuel_stops(candidates, total, 500, 10)
            purchased = sum(s.gallons_bought for s in plan.stops)
            unit = plan.total_cost / purchased if purchased else 0.0
            base_spend, base_arrival = simulate_fillup(
                [s.candidate for s in plan.stops], total, 500, 10, 50.0)
            base_net = base_spend - base_arrival * unit
            opt_net = plan.total_cost - plan.arrival_fuel_gallons * unit
            return (base_net - opt_net) / base_net * 100

        fwd = saving_pct(forward)
        bwd = saving_pct(backward)
        self.assertGreaterEqual(fwd, 0)
        self.assertGreaterEqual(bwd, 0)
        self.assertLess(abs(fwd - bwd), 5.0)


class DrivablePlanTests(unittest.TestCase):
    """min_stop_arrival / min_purchase / stop_penalty behaviour."""

    def test_min_stop_arrival_respected_on_seattle(self):
        plan = plan_fuel_stops(
            _seattle_candidates(), 1302.84, 500, 10,
            arrival_reserve_gallons=5.0, min_stop_arrival_gallons=2.0)
        self.assertTrue(plan.stops)
        for stop in plan.stops:
            self.assertGreaterEqual(stop.arrival_fuel_gallons, 2.0 - 1e-9)
        self.assertGreaterEqual(plan.arrival_fuel_gallons, 5.0 - 1e-9)

    def test_default_plan_may_arrive_empty_but_safe_does_not(self):
        plan = plan_fuel_stops(_seattle_candidates(), 1302.84, 500, 10)
        self.assertTrue(any(s.arrival_fuel_gallons < 2.0 for s in plan.stops))
        safe = plan_fuel_stops(
            _seattle_candidates(), 1302.84, 500, 10,
            arrival_reserve_gallons=5.0, min_stop_arrival_gallons=2.0,
            min_purchase_gallons=5.0, stop_penalty_usd=3.0)
        self.assertTrue(all(s.arrival_fuel_gallons >= 2.0 - 1e-9
                            for s in safe.stops))
        self.assertTrue(all(s.gallons_bought >= 5.0 - 1e-9
                            for s in safe.stops))

    def test_min_purchase_respected(self):
        plan = plan_fuel_stops(
            _seattle_candidates(), 1302.84, 500, 10,
            min_purchase_gallons=5.0)
        for stop in plan.stops:
            self.assertGreaterEqual(stop.gallons_bought, 5.0 - 1e-9)

    def test_stop_penalty_removes_micro_stop(self):
        # A slightly-cheaper station 15 mi after another tempts a
        # 1.6-gal splash; a $3 stop penalty must price it out.
        candidates = [
            cand(200, 3.00, 0.5, name="base"),
            cand(215, 2.98, 0.3, name="micro"),
            cand(600, 3.20, 0.5, name="late"),
        ]
        plain = plan_fuel_stops(candidates, 800, 500, 10)
        penalised = plan_fuel_stops(
            candidates, 800, 500, 10, stop_penalty_usd=3.0)
        self.assertLessEqual(len(penalised.stops), len(plain.stops))
        # The penalty prices stops into the objective: the penalised
        # plan's objective (spend + $3/stop) must not be worse.
        plain_objective = plain.total_cost + 3.0 * len(plain.stops)
        penalised_objective = penalised.total_cost + 3.0 * len(penalised.stops)
        self.assertLessEqual(penalised_objective, plain_objective + 1e-9)
        # And no surviving stop is a sub-5-gallon splash priced at $3.
        self.assertTrue(all(s.gallons_bought >= 5.0 or len(penalised.stops) == 1
                            for s in penalised.stops))

    def test_invalid_drivable_params_rejected(self):
        with self.assertRaises(ValueError):
            plan_fuel_stops([], 100, 500, 10, min_stop_arrival_gallons=60)
        with self.assertRaises(ValueError):
            plan_fuel_stops([], 100, 500, 10, min_purchase_gallons=60)
        with self.assertRaises(ValueError):
            plan_fuel_stops([], 100, 500, 10, stop_penalty_usd=-1)


if __name__ == "__main__":
    unittest.main()


def brute_force_lexicographic(cands, total_miles, range_miles, mpg,
                              step=0.25):
    """Lexicographic (fewest stops, then cheapest) brute-force optimum.

    Same discretised physics as brute_force_cost, but each state
    carries a (stops, cost) pair compared lexicographically.
    Returns (stops, cost) or None if infeasible.
    """
    import math

    tank = range_miles / mpg
    nodes = [(0.0, 0.0, None)] + [
        (c.mile, c.detour_miles, c.price) for c in cands] + [
        (total_miles, 0.0, None)]
    n = len(nodes)
    max_steps = int(round(tank / step))

    def leg(i, j):
        return (nodes[j][0] - nodes[i][0]) + nodes[i][1] / 2 + nodes[j][1] / 2

    INF = (10 ** 9, float("inf"))
    dp = [[INF] * (max_steps + 1) for _ in range(n)]
    dp[0][max_steps] = (0, 0.0)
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
                stops = base[0] + (1 if b > 0 else 0)
                for j in range(i + 1, n):
                    d = leg(i, j)
                    if d > range_miles + 1e-9:
                        break
                    need = d / mpg
                    if depart_fuel + 1e-9 < need:
                        continue
                    f2 = int(math.floor((depart_fuel - need) / step + 1e-9))
                    cand = (stops, base[1] + buy_cost)
                    if 0 <= f2 <= max_steps and cand < dp[j][f2]:
                        dp[j][f2] = cand
    best = min(dp[n - 1])
    return None if best == INF else best


class StrategyOptimizerTests(unittest.TestCase):
    def test_fewest_stops_hand_case(self):
        # Cheapest uses 2 stops ($105); fewest-stops uses 1 ($135).
        cands = [cand(250, 4.5), cand(450, 3.0), cand(650, 2.0)]
        cheap = plan_fuel_stops(cands, total_miles=950)
        self.assertEqual(len(cheap.stops), 2)
        self.assertAlmostEqual(cheap.total_cost, 105.0)
        fewest = plan_fuel_stops(
            cands, total_miles=950, stop_penalty_usd=1_000_000.0)
        self.assertEqual(len(fewest.stops), 1)
        self.assertEqual(fewest.stops[0].candidate.mile, 450)
        self.assertAlmostEqual(fewest.total_cost, 135.0)

    def test_fewest_stops_matches_brute_force_lexicographic(self):
        rng = random.Random(20261208)
        checked = 0
        for trial in range(120):
            n = rng.randint(1, 6)
            miles = sorted(rng.sample(range(60, 1400, 20), n))
            cands = [
                cand(m, round(rng.uniform(2.6, 5.5), 2),
                     detour=rng.choice([0.0, 0.0, 4.0, 10.0]))
                for m in miles
            ]
            total = miles[-1] + rng.choice([100, 200, 300, 400])
            brute = brute_force_lexicographic(cands, total, 500.0, 10.0)
            try:
                plan = plan_fuel_stops(
                    cands, total, 500.0, 10.0,
                    stop_penalty_usd=1_000_000.0)
            except InfeasibleRoute:
                self.assertIsNone(brute, f"trial {trial}")
                continue
            self.assertIsNotNone(brute, f"trial {trial}")
            # Continuous optimiser never needs more stops than the
            # floored-grid brute force; with equal stops its cost is
            # at most the brute-force cost (within grid slack below).
            self.assertLessEqual(len(plan.stops), brute[0],
                                 f"trial {trial}: stops")
            if len(plan.stops) == brute[0]:
                self.assertLessEqual(plan.total_cost, brute[1] + 1e-6,
                                     f"trial {trial}: cost")
                self.assertLessEqual(brute[1] - plan.total_cost, 4.0,
                                     f"trial {trial}: slack")
            checked += 1
        self.assertGreater(checked, 40)

    def test_balanced_detour_penalty_changes_choice(self):
        # A is cheaper per gallon but 40 mi off-route; B is on-route.
        a = cand(450, 2.70, detour=40.0, name="DetourCheap")
        b = cand(460, 3.10, detour=0.0, name="OnRoute")
        cheap = plan_fuel_stops([a, b], total_miles=900)
        self.assertEqual([s.candidate.name for s in cheap.stops],
                         ["DetourCheap"])
        balanced = plan_fuel_stops(
            [a, b], total_miles=900, stop_penalty_usd=8.0,
            detour_penalty_usd_per_mile=1.0)
        self.assertEqual([s.candidate.name for s in balanced.stops],
                         ["OnRoute"])

    def test_balanced_reserve_and_min_purchase(self):
        plan = plan_fuel_stops(
            [cand(450, 3.0)], total_miles=900,
            arrival_reserve_gallons=5.0, min_purchase_gallons=3.0,
            min_stop_arrival_gallons=2.0, stop_penalty_usd=8.0,
            detour_penalty_usd_per_mile=1.0)
        self.assertAlmostEqual(plan.stops[0].gallons_bought, 45.0)
        self.assertAlmostEqual(plan.arrival_fuel_gallons, 5.0)
        # A 0.5-gal top-up (for a 0.5-gal reserve) rounds up to the
        # 3-gal minimum purchase.
        plan = plan_fuel_stops(
            [cand(480, 3.0)], total_miles=500, min_purchase_gallons=3.0,
            arrival_reserve_gallons=0.5)
        self.assertAlmostEqual(plan.stops[0].gallons_bought, 3.0)
        self.assertAlmostEqual(plan.arrival_fuel_gallons, 3.0)

    def test_plan_legs_sum_and_tight_flag(self):
        from fuelroute.services.optimizer import plan_legs

        plan = plan_fuel_stops([cand(480, 3.0)], total_miles=900)
        legs = plan_legs(plan, 900.0, range_miles=500.0)
        self.assertEqual(len(legs), 2)
        self.assertAlmostEqual(
            sum(l["planned_miles"] for l in legs), plan.miles_driven)
        # 480 mi leg uses 96% of the 500 mi range: tight.
        self.assertTrue(legs[0]["tight"])
        self.assertFalse(legs[1]["tight"])

    def test_simulate_sequence_feasibility_recheck(self):
        from fuelroute.services.optimizer import (
            sequence_feasible, simulate_sequence)

        seq = [cand(450, 3.0, detour=20.0)]
        stops, fuel, miles = simulate_sequence(
            seq, 900.0, 50.0, 10.0, 50.0)
        self.assertTrue(sequence_feasible(stops, fuel, 50.0))
        self.assertAlmostEqual(miles, 920.0)
        # A much larger real detour makes the leg infeasible.
        bad = [cand(450, 3.0, detour=200.0)]
        stops, fuel, miles = simulate_sequence(
            bad, 900.0, 50.0, 10.0, 50.0)
        self.assertFalse(sequence_feasible(stops, fuel, 50.0))
