"""Minimum-cost fuel-stop planning via dynamic programming.

Problem: drive a route of ``total_miles``. The tank holds ``range_miles``
worth of fuel (``range_miles / mpg`` gallons). The vehicle starts with
``initial_fuel_gallons`` on board (a full tank by default) and must arrive
with at least ``arrival_reserve_gallons`` still in the tank. Candidate
stations sit at known route mile markers, each with a price per gallon and a
round-trip detour (driving off-route to the station and back burns fuel).
Choose stops and purchase amounts minimising total money spent, never
letting the tank run dry.

Why not the classic "gas station" greedy? With detours, greedy fails: it
will chase a slightly cheaper station whose detour burns more money than
the price saving. So we solve the problem exactly with DP.

DP formulation
--------------
State ``A[i][f]`` = minimum money spent to *arrive at mile marker i* with
``f`` gallons in the tank (fuel discretized to 0.1-gallon steps; arrival
fuel is floored to the grid so the DP never overstates fuel — the result
is optimal to within one grid step, ~$0.30 worst case).

Nodes: 0 = start, 1..n = candidate stations sorted by mile, n+1 =
destination. At each station the truck may:

* **Pass through** — depart mile i with the fuel it arrived with; or
* **Stop and buy** — drive detour/2 to the pumps (needs that much fuel on
  board), buy ``b`` gallons, drive detour/2 back. Departing fuel
  ``g = f - detour/mpg + b``; the tank must not overflow at the pumps.

Transition to a later node j burns ``gap(i, j) / mpg`` gallons.

The stop transition is computed in O(F) per station with a prefix minimum:
departing with g gallons after buying at i costs
``price_i * (g + detour_i/mpg) + min_f (A[i][f] - price_i * f)`` over all
feasible arrival fuels f. Propagating to later nodes is a shifted
element-wise minimum. With numpy this is O(n^2 * F) small vector ops —
a few hundred candidates plan in well under a second.

The optimal stop sequence is recovered by backtracking stored predecessor
pointers; purchase amounts are then derived by a backward pass over the
required departure levels, and the plan is re-simulated continuously
(exact leg burns) so reported totals reconcile exactly.
"""
import math
from dataclasses import dataclass, field

import numpy as np

FUEL_STEP_GALLONS = 0.1


class InfeasibleRoute(Exception):
    """Raised when no station is reachable within one tank on some segment.

    ``reason`` is "gap" for an uncovered segment, or "starting_fuel"
    when the planner rewrites the message for a partial/empty tank.
    """

    def __init__(self, from_mile, to_mile, range_miles, message=None,
                 reason="gap"):
        self.from_mile = from_mile
        self.to_mile = to_mile
        self.range_miles = range_miles
        self.reason = reason
        super().__init__(
            message or (
                f"No fuel station reachable between mile {from_mile:.0f} and mile "
                f"{to_mile:.0f}: gap of {to_mile - from_mile:.0f} miles exceeds "
                f"the {range_miles:.0f}-mile tank range."
            )
        )


@dataclass
class Candidate:
    """A station projected onto the route."""

    station_id: object          # opaque id (OPIS id / pk)
    name: str
    city: str
    state: str
    price: float                # USD per gallon
    mile: float                 # mile marker along the route
    detour_miles: float = 0.0   # round-trip detour off the route
    latitude: float = 0.0
    longitude: float = 0.0
    coordinate_precision: str = ""  # geocode tier: "nominatim" | "city"
    address: str = ""
    price_observations: int = 1
    price_min: float = 0.0
    price_max: float = 0.0
    route_latitude: float = 0.0   # projection point on the route
    route_longitude: float = 0.0


@dataclass
class PlannedStop:
    candidate: Candidate
    gallons_bought: float
    cost: float
    arrival_fuel_gallons: float   # fuel in tank at the pumps, before buying


@dataclass
class FuelPlan:
    stops: list = field(default_factory=list)  # list[PlannedStop]
    total_cost: float = 0.0
    gallons_purchased: float = 0.0
    gallons_consumed: float = 0.0
    miles_driven: float = 0.0     # route miles + detour miles of used stops
    arrival_fuel_gallons: float = 0.0


def _uncovered_segment(miles, detours, total_miles, range_miles,
                       initial_fuel_gallons=None, reserve_gallons=0.0,
                       mpg=10.0):
    """Widest gap no chain of stops can bridge (for the error message).

    Reachability honours the starting fuel (the first leg can only burn
    what is on board at mile 0) and the arrival reserve (the final leg
    must leave ``reserve_gallons`` in the tank).
    """
    nodes_mile = [0.0] + miles + [total_miles]
    nodes_det = [0.0] + detours + [0.0]
    dest = len(nodes_mile) - 1
    if initial_fuel_gallons is None:
        initial_fuel_gallons = range_miles / mpg

    def leg(i, j):
        return (nodes_mile[j] - nodes_mile[i]) + nodes_det[i] / 2 + nodes_det[j] / 2

    reachable = [False] * (dest + 1)
    reachable[0] = True
    for i in range(dest + 1):
        if not reachable[i]:
            continue
        # From the start only the initial fuel is available; after any
        # stop the tank can be refilled to full.
        max_leg = initial_fuel_gallons * mpg if i == 0 else range_miles
        # leg(i, j) is not monotonic in j (detours vary), so scan every
        # later node instead of breaking at the first unreachable one.
        for j in range(i + 1, dest + 1):
            limit = max_leg
            if j == dest:
                limit -= reserve_gallons * mpg
            if leg(i, j) <= limit + 1e-9:
                reachable[j] = True
    last = max(i for i in range(dest + 1) if reachable[i])
    if last >= dest:
        # Reachability alone bridges the route but a stricter rule
        # (e.g. minimum arrival fuel at stops) makes it infeasible;
        # report the final segment rather than indexing past it.
        return nodes_mile[dest - 1], nodes_mile[dest]
    return nodes_mile[last], nodes_mile[last + 1]


def simulate_fillup(stops, total_miles, range_miles, mpg,
                    initial_fuel_gallons):
    """Simulate "fill to full at these same stops" for savings math.

    ``stops`` is a sequence of Candidate-like objects (mile,
    detour_miles, price) in travel order. The vehicle drives each leg
    (route gap + half detour to the pumps), buys up to a full tank,
    drives the half detour back, and finally drives to the
    destination. Returns (spend_usd, arrival_fuel_gallons). Because
    the baseline ends with whatever fuel remains, savings must credit
    that leftover to be like-for-like (see planner).
    """
    tank = range_miles / mpg
    fuel = initial_fuel_gallons
    prev_mile = 0.0
    spend = 0.0
    for c in stops:
        half_gal = c.detour_miles / (2.0 * mpg)
        at_pumps = fuel - (c.mile - prev_mile) / mpg - half_gal
        bought = max(0.0, tank - at_pumps)
        spend += bought * c.price
        fuel = tank - half_gal
        prev_mile = c.mile
    fuel -= (total_miles - prev_mile) / mpg
    return spend, fuel


def simulate_sequence(seq, total_miles, tank, mpg, initial_fuel_gallons,
                      arrival_reserve_gallons=0.0,
                      min_stop_arrival_gallons=0.0,
                      min_purchase_gallons=0.0,
                      strict_min_purchase=True):
    """Continuous purchase optimisation on a fixed stop sequence.

    For a fixed sequence of stops the exact optimum is the classic
    look-ahead rule: at each stop buy only enough to reach the next
    cheaper stop (or the destination), capped by tank capacity. Leg
    burns include each stop's detour (half before the pumps, half
    after), so reported purchases and totals reconcile exactly:
    initial fuel + purchased - consumed == arrival fuel.

    Drivability guards fold into the same rule: the required fuel at
    this stop's pumps is the max over every later stop up to the
    look-ahead target of (burn to that stop's pumps + its minimum
    arrival), so no intermediate stop is reached below
    min_stop_arrival_gallons; purchases are then rounded up to
    min_purchase_gallons. In strict mode a purchase that cannot
    reach min_purchase within tank space becomes 0 (the caller may
    prune the stop and re-simulate); relaxed mode caps such
    purchases at the available space instead.

    Returns (stops, arrival_fuel_gallons, miles_driven). Stops with
    a zero purchase are included; callers that want them pruned
    re-simulate without them (see plan_fuel_stops).
    """
    stops = []
    fuel = initial_fuel_gallons
    prev_mile = 0.0
    miles_driven = total_miles
    for i, c in enumerate(seq):
        half_gal = c.detour_miles / (2.0 * mpg)
        at_pumps = fuel - (c.mile - prev_mile) / mpg - half_gal
        # Look-ahead target: next cheaper stop, else destination
        # (whose arrival must keep the reserve).
        target_idx = None
        for j in range(i + 1, len(seq)):
            if seq[j].price < c.price:
                target_idx = j
                break
        # Required fuel at this stop's pumps after buying: enough
        # to reach the target (or destination) while arriving at
        # every intermediate stop with >= min_stop_arrival.
        need = half_gal  # own return leg is part of every burn below
        last = target_idx if target_idx is not None else len(seq) - 1
        for j in range(i + 1, last + 1):
            nxt = seq[j]
            burn = (half_gal + (nxt.mile - c.mile) / mpg
                    + nxt.detour_miles / (2.0 * mpg))
            need = max(need, burn + min_stop_arrival_gallons)
        if target_idx is None:
            need = max(
                need,
                half_gal + (total_miles - c.mile) / mpg
                + arrival_reserve_gallons)
        bought = max(0.0, min(tank, need) - at_pumps)
        if 0.0 < bought < min_purchase_gallons:
            if min_purchase_gallons <= tank - at_pumps + 1e-9:
                bought = min_purchase_gallons
            elif strict_min_purchase:
                bought = 0.0
            else:
                bought = max(0.0, tank - at_pumps)
        stops.append(
            PlannedStop(
                candidate=c,
                gallons_bought=float(bought),
                cost=float(bought * c.price),
                arrival_fuel_gallons=float(at_pumps),
            )
        )
        fuel = at_pumps + bought - half_gal
        miles_driven += c.detour_miles
        prev_mile = c.mile
    fuel -= (total_miles - prev_mile) / mpg
    return stops, fuel, miles_driven


def sequence_feasible(stops, arrival_fuel_gallons, tank,
                      arrival_reserve_gallons=0.0,
                      min_stop_arrival_gallons=0.0):
    """Exact continuous feasibility of a simulated sequence.

    Used to re-check a plan after its detours are replaced with
    road-network distances: every stop must be reached with at
    least the minimum arrival fuel (and never below zero), no
    purchase may overflow the tank, and the destination arrival
    must keep the reserve.
    """
    if arrival_fuel_gallons < arrival_reserve_gallons - 1e-9:
        return False
    for s in stops:
        if s.arrival_fuel_gallons < max(0.0, min_stop_arrival_gallons) - 1e-9:
            return False
        if s.arrival_fuel_gallons + s.gallons_bought > tank + 1e-9:
            return False
        if s.gallons_bought < -1e-9:
            return False
    return True


def plan_legs(plan, total_miles, range_miles=None):
    """Per-leg distances for a plan (start → stops → destination).

    Each leg's planned miles are its route gap plus half of each
    endpoint stop's round-trip detour (the half driven leaving the
    previous stop and the half driven reaching the next), so leg
    planned miles sum to base route miles + total detour miles.
    ``tight`` flags legs using at least 95% of the full-tank range.
    """
    nodes = [(0.0, 0.0, "Start")]
    for s in plan.stops:
        nodes.append((s.candidate.mile, s.candidate.detour_miles,
                      s.candidate.name))
    nodes.append((total_miles, 0.0, "Destination"))
    legs = []
    for i in range(len(nodes) - 1):
        from_mile, from_det, from_name = nodes[i]
        to_mile, to_det, to_name = nodes[i + 1]
        route_miles = to_mile - from_mile
        detour_miles = from_det / 2.0 + to_det / 2.0
        planned = route_miles + detour_miles
        legs.append({
            "index": i,
            "from_name": from_name,
            "to_name": to_name,
            "from_mile": from_mile,
            "to_mile": to_mile,
            "route_miles": route_miles,
            "detour_miles": detour_miles,
            "planned_miles": planned,
            "tight": bool(range_miles) and planned >= 0.95 * range_miles,
        })
    return legs


def plan_fuel_stops(candidates, total_miles, range_miles=500.0, mpg=10.0,
                    initial_fuel_gallons=None, arrival_reserve_gallons=0.0,
                    min_stop_arrival_gallons=0.0, min_purchase_gallons=0.0,
                    stop_penalty_usd=0.0, detour_penalty_usd_per_mile=0.0):
    """Return the minimum-cost FuelPlan (exact up to the 0.1-gal grid).

    ``candidates`` is an iterable of Candidate (any order). The vehicle
    starts at mile 0 with ``initial_fuel_gallons`` on board (default: a
    full tank) and must reach ``total_miles`` with at least
    ``arrival_reserve_gallons`` left. With zero starting fuel the trip
    is feasible only if a station sits at mile ~0 with no detour fuel
    needed to reach its pumps. Raises InfeasibleRoute if some segment
    has no reachable station.

    Drivability guards (all default off, assignment behaviour):
    ``min_stop_arrival_gallons`` requires at least that much fuel in
    the tank on arrival at every stop's pumps; ``min_purchase_gallons``
    rounds any purchase up to at least that many gallons (capped by
    tank space); ``stop_penalty_usd`` adds a fixed cost per stop to
    the DP objective so micro-stops must earn their place (the
    penalty guides choice only — reported totals are spend only).
    A very large stop penalty yields the lexicographic
    fewest-stops-then-cheapest objective.
    ``detour_penalty_usd_per_mile`` prices each detour mile in the
    objective (detour-time cost for the Balanced strategy); it is
    fixed per chosen stop, so the continuous purchase refinement
    stays optimal for the sequence.
    """
    tank = range_miles / mpg
    if initial_fuel_gallons is None:
        initial_fuel_gallons = tank
    if not 0.0 <= initial_fuel_gallons <= tank + 1e-9:
        raise ValueError("initial_fuel_gallons must be within [0, tank]")
    if not 0.0 <= arrival_reserve_gallons <= tank + 1e-9:
        raise ValueError("arrival_reserve_gallons must be within [0, tank]")
    if not 0.0 <= min_stop_arrival_gallons <= tank + 1e-9:
        raise ValueError("min_stop_arrival_gallons must be within [0, tank]")
    if not 0.0 <= min_purchase_gallons <= tank + 1e-9:
        raise ValueError("min_purchase_gallons must be within [0, tank]")
    if stop_penalty_usd < 0:
        raise ValueError("stop_penalty_usd must be >= 0")
    if detour_penalty_usd_per_mile < 0:
        raise ValueError("detour_penalty_usd_per_mile must be >= 0")
    # Grid integrity: scale the step for large tanks so the grid stays
    # ~500 steps, and floor the step count so the grid never exceeds the
    # tank (round() could put the top grid point above tank capacity).
    step = max(FUEL_STEP_GALLONS, tank / 500.0)
    n_steps = int(math.floor(tank / step + 1e-9))  # fuel grid: 0..n_steps
    grid = np.arange(n_steps + 1) * step        # gallons at each grid index
    INF = np.inf

    # Sort by mile; drop candidates past the destination.
    cands = sorted(
        (c for c in candidates if 0.0 <= c.mile <= total_miles),
        key=lambda c: c.mile,
    )
    miles = [c.mile for c in cands]
    n = len(cands)
    dest = n + 1
    node_mile = [0.0] + miles + [total_miles]

    # A[i] = min cost to arrive at node i with grid fuel; pred[i][f] =
    # (prev_node, depart_grid_index_at_prev) achieving it.
    A = [np.full(n_steps + 1, INF) for _ in range(dest + 1)]
    pred = [np.full(n_steps + 1, -1, dtype=np.int64) for _ in range(dest + 1)]
    pred_g = [np.full(n_steps + 1, -1, dtype=np.int64) for _ in range(dest + 1)]
    # depart_src[i][g] = arrival grid index at i that produced the best
    # departure with g gallons (== g for pass-through; < g-ish for a stop).
    depart_src = [np.full(n_steps + 1, -1, dtype=np.int64) for _ in range(dest + 1)]
    # depart_bought[i][g] = True when the best departure with g gallons
    # from node i involved buying fuel there (explicit stop flag).
    depart_bought = [np.zeros(n_steps + 1, dtype=bool) for _ in range(dest + 1)]

    # Start state: initial fuel floored to the grid (never overstates
    # the fuel on board, matching the conservative arrival flooring).
    start_idx = int(math.floor(initial_fuel_gallons / step + 1e-9))
    start_idx = min(start_idx, n_steps)
    A[0][start_idx] = 0.0

    for i in range(dest):
        arrival = A[i]
        if np.all(np.isinf(arrival)):
            continue

        # --- Departure costs from node i ---------------------------------
        depart = arrival.copy()                 # pass through: depart as arrived
        src = np.arange(n_steps + 1)            # pass-through source = itself
        bought_flag = np.zeros(n_steps + 1, dtype=bool)
        if 1 <= i <= n:                         # station: stopping is an option
            c = cands[i - 1]
            detour_gal = c.detour_miles / mpg   # fuel burned on the round trip
            half_gal = detour_gal / 2.0         # fuel needed to reach the pumps
            # Departing with g after buying b: b = g - f + detour_gal > 0,
            # pump constraint: f - half_gal + b <= tank  <=>  g + half_gal <= tank.
            # cost(g) = price*(g + detour_gal) + min_f (A[f] - price*f)
            # over f with f >= half_gal and f < g + detour_gal.
            # Drivability: arrival at the pumps (f - half_gal) must keep
            # at least min_stop_arrival_gallons in the tank, and each
            # stop adds stop_penalty_usd to the objective.
            base = arrival - c.price * grid
            min_arrival_f = half_gal + min_stop_arrival_gallons
            base[grid < min_arrival_f - 1e-9] = INF  # cannot reach/arrive dry
            prefix_min = np.minimum.accumulate(base)
            prefix_arg = np.zeros(n_steps + 1, dtype=np.int64)
            best = INF
            best_idx = -1
            for k in range(n_steps + 1):
                if base[k] < best:
                    best, best_idx = base[k], k
                prefix_arg[k] = best_idx
            # f must satisfy f < g + detour_gal  ->  f index <= g_idx + detour_steps - 1
            detour_steps = int(math.floor(detour_gal / step + 1e-9))
            for g_idx in range(n_steps + 1):
                g = grid[g_idx]
                if g + half_gal > tank + 1e-9:
                    continue  # would overflow the tank at the pumps
                f_max_idx = min(n_steps, g_idx + detour_steps)
                # b > 0 strictly: f < g + detour_gal; when detour_gal is an
                # exact grid multiple, f == g + detour_gal means b == 0.
                if abs(detour_gal - detour_steps * step) < 1e-9 and detour_steps > 0:
                    f_max_idx = min(n_steps, g_idx + detour_steps - 1)
                if f_max_idx < 0 or prefix_arg[f_max_idx] < 0:
                    continue
                f_idx = prefix_arg[f_max_idx]
                if np.isinf(prefix_min[f_max_idx]):
                    continue
                cost = (c.price * (g + detour_gal) + prefix_min[f_max_idx]
                        + stop_penalty_usd
                        + detour_penalty_usd_per_mile * c.detour_miles)
                if cost < depart[g_idx] - 1e-12:
                    depart[g_idx] = cost
                    src[g_idx] = f_idx
                    bought_flag[g_idx] = True
        depart_src[i] = src
        depart_bought[i] = bought_flag

        # --- Propagate to later nodes ------------------------------------
        for j in range(i + 1, dest + 1):
            gap_gal = (node_mile[j] - node_mile[i]) / mpg
            if gap_gal > tank + 1e-9:
                break  # nodes are sorted; further gaps only grow
            shift = int(math.ceil(gap_gal / step - 1e-9))  # floor arrival fuel
            if shift > n_steps:
                continue
            # Arriving at j with grid index k came from departing i with
            # index k + shift (conservative: burn rounded up to the grid).
            cand_costs = depart[shift:]
            target = A[j][: n_steps + 1 - shift]
            better = cand_costs < target - 1e-12
            if np.any(better):
                idx = np.where(better)[0]
                target[idx] = cand_costs[idx]
                pred[j][idx] = i
                pred_g[j][idx] = idx + shift

    # Destination acceptance: grid arrival fuel must meet the reserve.
    # Grid arrivals are floored (conservative), so meeting the reserve
    # on the grid guarantees it in the continuous re-simulation.
    min_arr_idx = int(math.ceil(arrival_reserve_gallons / step - 1e-9))
    min_arr_idx = min(min_arr_idx, n_steps)
    if np.all(np.isinf(A[dest][min_arr_idx:])):
        seg = _uncovered_segment(
            miles, [c.detour_miles for c in cands], total_miles,
            range_miles, initial_fuel_gallons=initial_fuel_gallons,
            reserve_gallons=arrival_reserve_gallons, mpg=mpg)
        raise InfeasibleRoute(seg[0], seg[1], range_miles)

    # --- Backtrack: recover the chosen stop sequence -----------------------
    f_idx = min_arr_idx + int(np.argmin(A[dest][min_arr_idx:]))
    dest_arr_idx = f_idx
    node = dest
    chosen_rev = []  # (node_index, arrival_grid_idx_at_node)
    while node > 0:
        prev = int(pred[node][f_idx])
        g_idx = int(pred_g[node][f_idx])
        src_idx = int(depart_src[prev][g_idx])
        if 1 <= prev <= n and depart_bought[prev][g_idx]:
            chosen_rev.append((prev, src_idx))
        node, f_idx = prev, src_idx
    chosen = list(reversed(chosen_rev))  # [(node, arr_idx), ...] in travel order

    def _shift(from_node, to_node):
        gap_gal = (node_mile[to_node] - node_mile[from_node]) / mpg
        return int(math.ceil(gap_gal / step - 1e-9))

    # --- Continuous purchase optimisation on the fixed stop sequence -----
    # Delegates to simulate_sequence (look-ahead rule; see its
    # docstring). Rounding a purchase up can make a later stop's
    # purchase zero — such stops are dropped and the sequence
    # re-simulated (their detour is no longer driven).
    plan = FuelPlan()
    seq = [cands[node_i - 1] for node_i, _ in chosen]

    def _refine(strict):
        trial_seq = list(seq)
        for _ in range(len(trial_seq) + 1):
            stops, fuel, miles_driven = simulate_sequence(
                trial_seq, total_miles, tank, mpg, initial_fuel_gallons,
                arrival_reserve_gallons=arrival_reserve_gallons,
                min_stop_arrival_gallons=min_stop_arrival_gallons,
                min_purchase_gallons=min_purchase_gallons,
                strict_min_purchase=strict)
            kept = [s.candidate for s in stops if s.gallons_bought > 1e-9]
            if len(kept) == len(trial_seq):
                break
            trial_seq = kept
        feasible = (
            fuel >= arrival_reserve_gallons - 1e-9
            and all(s.arrival_fuel_gallons
                    >= min_stop_arrival_gallons - step - 1e-9 for s in stops)
        )
        return stops, fuel, miles_driven, feasible

    stops, fuel, miles_driven, feasible = _refine(strict=True)
    if not feasible:
        stops, fuel, miles_driven, feasible = _refine(strict=False)
    plan.stops = stops
    plan.miles_driven = miles_driven

    if fuel < arrival_reserve_gallons - 1e-9:
        # Defensive: the DP's floored grid should make this unreachable.
        seg = _uncovered_segment(
            miles, [c.detour_miles for c in cands], total_miles,
            range_miles, initial_fuel_gallons=initial_fuel_gallons,
            reserve_gallons=arrival_reserve_gallons, mpg=mpg)
        raise InfeasibleRoute(seg[0], seg[1], range_miles)
    if any(s.arrival_fuel_gallons < min_stop_arrival_gallons - step - 1e-9
           for s in plan.stops):
        seg = _uncovered_segment(
            miles, [c.detour_miles for c in cands], total_miles,
            range_miles, initial_fuel_gallons=initial_fuel_gallons,
            reserve_gallons=arrival_reserve_gallons, mpg=mpg)
        raise InfeasibleRoute(seg[0], seg[1], range_miles)

    plan.arrival_fuel_gallons = float(fuel)
    plan.gallons_purchased = sum(s.gallons_bought for s in plan.stops)
    plan.miles_driven = miles_driven
    plan.gallons_consumed = miles_driven / mpg
    plan.total_cost = sum(s.cost for s in plan.stops)
    return plan
