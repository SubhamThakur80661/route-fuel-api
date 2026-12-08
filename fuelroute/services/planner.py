"""End-to-end trip planning: geocode → route(s) → candidates → optimise.

External calls per uncached request: ≤2 geocode lookups (Nominatim,
falling back to the local index and Photon) + 1 routing lookup (OSRM,
falling back to Valhalla) + at most one road-detour lookup per
recommended stop of the selected plan (cached per station + route
point). Actual HTTP attempts are counted in meta. Everything else
is local (station index + optimiser), which is what keeps
responses fast. Only the computed alternatives are cached (keyed by
rounded coordinates + parameters); start/finish/parameters are
rebuilt from the current request on every response, cache hit or not.

Strategies (``strategy`` request parameter, default ``cheapest``):

* ``cheapest`` — minimum en-route spend (the original objective).
* ``fewest_stops`` — lexicographic: fewest stops first, then
  cheapest (a stop penalty large enough to dominate any fuel-cost
  difference in the DP objective).
* ``balanced`` — minimise spend + $8 per stop + detour-time cost
  ($30/hour value of time at 30 mph average detour speed =
  $1.00 per detour mile), with a default arrival reserve of 10%
  of the tank (``arrival_reserve_pct``), at least 2 gal on board
  at every stop and at least 3-gal purchases. This folds the old
  demo "Safe plan" into a named strategy.

All strategies share the same feasibility rules (reachability,
tank capacity, nonnegative purchases, detour fuel, arrival
reserve) and deterministic tie-breaking (DP argmin order, then
fastest duration for route-alternative selection).

Distances reconcile explicitly: ``base_route_miles`` (provider
route distance) + ``detour_miles_total`` (chosen stops' detours)
= ``planned_miles``, and per-leg planned miles sum to the same
total. After optimisation the selected plan's stop detours are
re-measured on the road network (route point → station → route
point); purchases are re-simulated with those detours and the
plan is kept only if it stays feasible, otherwise the estimate
plan is returned flagged (``detour_fallback``).

Savings are computed like-for-like: the fill-up baseline simulates
"fill to full at these same stops" (same stop sequence, same initial
fuel), and both plans' leftover arrival fuel is credited at the
plan's weighted-average purchase price before comparing. Comparing
raw spend alone would flatter the optimiser, because the fill-up
plan arrives holding fuel it paid for.
"""
import dataclasses
import hashlib
import logging
import time
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.core.cache import cache

from .geocoding import (
    GeocodeError, geocode_cache_key, geocode_place, parse_coordinates,
)
from .geometry import haversine_miles, simplify_coords
from .optimizer import (
    FuelPlan, InfeasibleRoute, plan_fuel_stops, plan_legs,
    simulate_fillup,
)
from .routing import (
    get_routes, reset_route_call_count, road_detour_miles,
    route_call_count, route_cache_key,
)
from .stations import catalogue_mean_price, stations_near_route
from .us_boundary import in_conus

logger = logging.getLogger(__name__)

PRICE_SOURCE = (
    "OPIS snapshot dataset — fuel type & observation date not "
    "specified in source; demo prices, not live (treated as "
    "USD/gallon)"
)

# Start/finish resolving closer than this are the same trip endpoint.
SAME_LOCATION_MILES = 1.0

# A leg using at least this fraction of the full-tank range is
# flagged as tight (little margin for error).
TIGHT_LEG_FRACTION = 0.95

STRATEGIES = ("cheapest", "fewest_stops", "balanced")

# Fewest-stops lexicographic objective: a per-stop penalty larger
# than any plausible fuel-spend difference (a full trip costs at
# most a few thousand dollars), so stop count dominates and cost
# breaks ties.
FEWEST_STOPS_PENALTY_USD = 1_000_000.0

# Balanced strategy weights (documented in the README):
#   objective = en-route spend
#             + BALANCED_STOP_PENALTY_USD * stops
#             + BALANCED_DETOUR_USD_PER_MILE * detour miles
# The detour price is a detour-time cost: $30/hour value of time
# at a 30 mph average detour speed = $1.00 per detour mile.
BALANCED_STOP_PENALTY_USD = 8.0
BALANCED_DETOUR_USD_PER_MILE = 1.0
BALANCED_DEFAULT_RESERVE_PCT = 0.10
BALANCED_MIN_STOP_ARRIVAL_GALLONS = 2.0
BALANCED_MIN_PURCHASE_GALLONS = 3.0


class SameLocationError(Exception):
    """Raised when start and finish are the same place (HTTP 400)."""


class CoverageError(Exception):
    """Raised when an endpoint is in the USA but outside the
    contiguous-US road network this planner covers (HTTP 422)."""


def _strategy_params(strategy, base):
    """Effective optimiser parameters for one strategy.

    ``base`` carries the request-level values. Cheapest uses them
    unchanged (preserving the original behaviour and hero numbers);
    fewest-stops adds the lexicographic penalty; balanced applies
    its weights and drivability floors on top of the request values
    (request values can only raise the floors).
    """
    tank = base["tank_gallons"]
    reserve = base["arrival_reserve_gallons"]
    if base.get("arrival_reserve_pct") is not None:
        reserve = max(reserve, base["arrival_reserve_pct"] * tank)
    params = {
        "arrival_reserve_gallons": reserve,
        "min_stop_arrival_gallons": base["min_stop_arrival_gallons"],
        "min_purchase_gallons": base["min_purchase_gallons"],
        "stop_penalty_usd": base["stop_penalty_usd"],
        "detour_penalty_usd_per_mile": 0.0,
    }
    if strategy == "fewest_stops":
        params["stop_penalty_usd"] = (
            FEWEST_STOPS_PENALTY_USD + base["stop_penalty_usd"])
    elif strategy == "balanced":
        pct = base.get("arrival_reserve_pct")
        if pct is None:
            pct = BALANCED_DEFAULT_RESERVE_PCT
        params["arrival_reserve_gallons"] = max(reserve, pct * tank)
        params["min_stop_arrival_gallons"] = max(
            params["min_stop_arrival_gallons"],
            BALANCED_MIN_STOP_ARRIVAL_GALLONS)
        params["min_purchase_gallons"] = max(
            params["min_purchase_gallons"],
            BALANCED_MIN_PURCHASE_GALLONS)
        params["stop_penalty_usd"] = (
            BALANCED_STOP_PENALTY_USD + base["stop_penalty_usd"])
        params["detour_penalty_usd_per_mile"] = (
            BALANCED_DETOUR_USD_PER_MILE)
    return params


def _objective_usd(strategy, spend, stops, detour_miles_total):
    """Strategy objective for comparison/selection (spend-based)."""
    if strategy == "balanced":
        return (spend + BALANCED_STOP_PENALTY_USD * stops
                + BALANCED_DETOUR_USD_PER_MILE * detour_miles_total)
    return spend


def _count_geocode_calls(texts):
    """Upstream geocode lookups these texts will make.

    Counted from cache state before the lookups run: raw coordinates
    never call upstream, and a cached place name costs no call.
    Anything else costs one upstream lookup (Nominatim, with the
    local index and Photon as fallbacks).
    """
    keys = set()
    for text in texts:
        key = geocode_cache_key(text)
        if key is not None and cache.get(key) is None:
            keys.add(key)
    return len(keys)


def _geocode_tagged(text, field):
    try:
        return geocode_place(text)
    except GeocodeError as exc:
        exc.field = field
        raise


def _detour_display(candidate, detour_source):
    """Display range for a stop's detour (honest about precision).

    City-centroid coordinates are approximate, so their detour is
    shown as an estimate range; POI-verified stops show the
    measured/estimated value directly.
    """
    d = candidate.detour_miles
    if candidate.coordinate_precision == "city" \
            and detour_source == "estimate":
        lo = max(0.0, round(d * 0.7, 1))
        hi = round(d * 1.4, 1)
        if hi <= lo:
            hi = round(lo + 0.5, 1)
        return {"min_miles": lo, "max_miles": hi,
                "basis": "city_centroid_estimate"}
    basis = ("road_network" if detour_source == "road_network"
             else "straight_line_estimate")
    return {"min_miles": round(d, 1), "max_miles": round(d, 1),
            "basis": basis}


def _stop_payload(stop, tank_gallons, marginal_saving_usd="unset",
                  detour_source="estimate", tight_leg_in=False):
    c = stop.candidate
    # API-facing precision labels for the loader's geocode tiers:
    # "nominatim" = the truck stop itself matched in OSM ("poi");
    # "city" = GeoNames city centroid, i.e. approximate ("city_centroid").
    precision = {"nominatim": "poi", "city": "city_centroid"}.get(
        c.coordinate_precision, "unknown")
    confidence = {
        "poi": "Verified POI",
        "city_centroid": "Approximate city-level",
    }.get(precision, "Approximate city-level")
    payload = {
        "name": c.name,
        "city": c.city,
        "state": c.state,
        "address": c.address,
        "opis_id": c.station_id,
        "latitude": round(c.latitude, 6),
        "longitude": round(c.longitude, 6),
        "route_point_latitude": round(c.route_latitude, 6),
        "route_point_longitude": round(c.route_longitude, 6),
        "coordinate_precision": precision,
        "coordinate_confidence": confidence,
        "mile_marker": round(c.mile, 1),
        "detour_miles_round_trip": round(c.detour_miles, 2),
        "detour_source": detour_source,
        "detour_display": _detour_display(c, detour_source),
        "tight_leg_in": bool(tight_leg_in),
        "price_per_gallon": round(c.price, 4),
        "price_observations": c.price_observations,
        "price_min_usd": round(c.price_min, 4),
        "price_max_usd": round(c.price_max, 4),
        "gallons_bought": round(stop.gallons_bought, 2),
        "cost_usd": round(stop.cost, 2),
        "fuel_on_arrival_gallons": round(stop.arrival_fuel_gallons, 2) + 0.0,
        # Fuel in the tank after this stop's purchase (capped at tank
        # capacity; the optimiser never plans a purchase above it).
        "fuel_after_refuelling_gallons": round(
            min(tank_gallons,
                stop.arrival_fuel_gallons + stop.gallons_bought), 2) + 0.0,
    }
    if marginal_saving_usd != "unset":
        payload["marginal_saving_usd"] = marginal_saving_usd
    return payload


def _legs_payload(plan, route_distance_miles, range_miles,
                  start_name="Start", finish_name="Destination"):
    """Rounded per-leg distances summing to planned miles.

    Leg planned miles are rounded to 0.1 mi and the last leg
    absorbs the rounding residual, so the legs sum exactly to
    ``planned_miles`` (= base + detours, rounded the same way).
    Also returns tight-leg warnings.
    """
    raw_legs = plan_legs(plan, route_distance_miles,
                         range_miles=range_miles)
    base = round(route_distance_miles, 1)
    detour_total = round(
        sum(s.candidate.detour_miles for s in plan.stops), 1)
    planned = round(base + detour_total, 1)

    legs = []
    for leg in raw_legs:
        legs.append({
            "index": leg["index"],
            "from_name": start_name if leg["index"] == 0
            else leg["from_name"],
            "to_name": finish_name
            if leg["index"] == len(raw_legs) - 1 else leg["to_name"],
            "from_mile": round(leg["from_mile"], 1),
            "to_mile": round(leg["to_mile"], 1),
            "route_miles": round(leg["route_miles"], 1),
            "detour_miles": round(leg["detour_miles"], 1),
            "planned_miles": round(leg["planned_miles"], 1),
            "tight": leg["tight"],
        })
    if legs:
        residual = round(
            planned - sum(l["planned_miles"] for l in legs), 1)
        legs[-1]["planned_miles"] = round(
            legs[-1]["planned_miles"] + residual, 1)

    warnings = []
    for leg in legs:
        if leg["tight"]:
            warnings.append({
                "code": "tight_leg",
                "leg_index": leg["index"],
                "from_name": leg["from_name"],
                "to_name": leg["to_name"],
                "planned_miles": leg["planned_miles"],
                "range_miles": range_miles,
                "message": (
                    f"Tight leg — little margin: "
                    f"{leg['planned_miles']:.0f} mi of "
                    f"{range_miles:.0f} mi range "
                    f"({leg['from_name']} → {leg['to_name']})."),
            })
    distances = {
        "base_route_miles": base,
        "detour_miles_total": detour_total,
        "planned_miles": planned,
    }
    return legs, distances, warnings


def _totals_for(plan, route_distance_miles, params, strategy,
                start_name="Start", finish_name="Destination"):
    """Totals + legs + warnings for one plan (reconciles exactly)."""
    tank_gallons = params["tank_gallons"]
    stops_payload = [_stop_payload(s, tank_gallons) for s in plan.stops]
    gallons_purchased = round(
        sum(s["gallons_bought"] for s in stops_payload), 2)
    # Total is exactly the sum of the rounded per-stop costs.
    fuel_cost = round(sum(s["cost_usd"] for s in stops_payload), 2)
    gallons_consumed = round(plan.gallons_consumed, 2)
    legs, distances, warnings = _legs_payload(
        plan, route_distance_miles, params["range_miles"],
        start_name=start_name, finish_name=finish_name)
    miles_driven = distances["planned_miles"]
    # Trip fuel cost: value ALL fuel burned, not just en-route purchases.
    # With purchases, use the trip's weighted-average price paid; with
    # none (starting tank covered the trip), use the catalogue mean.
    if gallons_purchased > 0:
        unit_price = fuel_cost / gallons_purchased
    else:
        unit_price = catalogue_mean_price()
    consumption_cost = round(gallons_consumed * unit_price, 2)
    cost_per_mile = (
        round(consumption_cost / miles_driven, 4) if miles_driven > 0 else 0.0
    )

    # Like-for-like savings vs filling to full at these same stops:
    # simulate the fill-up policy on the chosen sequence, then credit
    # both plans' leftover arrival fuel at the unit price.
    baseline_spend, baseline_arrival = simulate_fillup(
        [s.candidate for s in plan.stops], route_distance_miles,
        params["range_miles"], params["mpg"],
        params["initial_fuel_gallons"])
    optimal_leftover_credit = plan.arrival_fuel_gallons * unit_price
    baseline_leftover_credit = baseline_arrival * unit_price
    baseline_net = baseline_spend - baseline_leftover_credit
    optimal_net = fuel_cost - optimal_leftover_credit
    savings = baseline_net - optimal_net
    savings_pct = (savings / baseline_net * 100) if baseline_net > 0 else 0.0

    totals = {
        "stops": len(plan.stops),
        "base_route_miles": distances["base_route_miles"],
        "detour_miles_total": distances["detour_miles_total"],
        "planned_miles": distances["planned_miles"],
        "miles_driven_incl_detours": miles_driven,
        "gallons_purchased": gallons_purchased,
        "gallons_consumed": gallons_consumed,
        "fuel_cost_usd": fuel_cost,
        "en_route_spend_usd": fuel_cost,
        "consumption_cost_usd": consumption_cost,
        "total_fuel_cost_usd": consumption_cost,
        "cost_per_mile_usd": cost_per_mile,
        "unit_price_usd_per_gallon": round(unit_price, 4),
        "fuel_remaining_on_arrival_gallons": round(
            plan.arrival_fuel_gallons, 2) + 0.0,
        "fillup_baseline_spend_usd": round(baseline_spend, 2),
        "fillup_baseline_arrival_gallons": round(baseline_arrival, 2) + 0.0,
        "baseline_leftover_credit_usd": round(baseline_leftover_credit, 2),
        "leftover_credit_usd": round(optimal_leftover_credit, 2),
        "savings_vs_fillup_usd": round(savings, 2) + 0.0,
        "savings_vs_fillup_pct": round(savings_pct, 1) + 0.0,
        "spend_saving_vs_fillup_usd": round(baseline_spend - fuel_cost, 2) + 0.0,
        "objective_usd": round(_objective_usd(
            strategy, fuel_cost, len(plan.stops),
            distances["detour_miles_total"]), 2),
    }
    return totals, legs, warnings


def _shape_geojson(geojson, geometry):
    """Apply the request's geometry mode to a route GeoJSON geometry."""
    if geometry == "none":
        return None
    if geometry == "simplified" and geojson:
        coords = [(lat, lng) for lng, lat in geojson["coordinates"]]
        simplified = simplify_coords(coords)
        return {
            "type": "LineString",
            "coordinates": [[lng, lat] for lat, lng in simplified],
        }
    return geojson


def _route_payload(route_tuple, geometry):
    _polyline, geojson, distance_miles, duration_s, steps = route_tuple
    shaped = _shape_geojson(geojson, geometry)
    return {
        "distance_miles": round(distance_miles, 1),
        "duration_hours": round(duration_s / 3600, 2),
        "duration_minutes": round(duration_s / 60, 1),
        "duration_basis": "free-flow, no traffic",
        "geojson": ({"type": "Feature",
                     "properties": {"name": "driving route"},
                     "geometry": shaped} if shaped is not None else None),
        "geometry_format": geometry,
        "steps": steps,
    }


def _optimise(candidates, route_distance_miles, params, sparams):
    return plan_fuel_stops(
        candidates, route_distance_miles, params["range_miles"],
        params["mpg"],
        initial_fuel_gallons=params["initial_fuel_gallons"],
        arrival_reserve_gallons=sparams["arrival_reserve_gallons"],
        min_stop_arrival_gallons=sparams["min_stop_arrival_gallons"],
        min_purchase_gallons=sparams["min_purchase_gallons"],
        stop_penalty_usd=sparams["stop_penalty_usd"],
        detour_penalty_usd_per_mile=sparams["detour_penalty_usd_per_mile"],
    )


def _plan_alternative(route_tuple, params, excluded_ids, strategy,
                      start_name="Start", finish_name="Destination"):
    """Optimise one route alternative under every strategy.

    Returns a computed dict with per-strategy plans/totals. Raises
    InfeasibleRoute (route attached) when the *requested* strategy
    has no feasible plan on this alternative; other strategies may
    individually be infeasible (recorded as None) without failing
    the alternative.
    """
    polyline, geojson, distance_miles, duration_s, steps = route_tuple
    candidates = [
        c for c in stations_near_route(polyline, params["corridor_miles"])
        if str(c.station_id) not in excluded_ids
    ]
    plans = {}
    totals = {}
    legs = {}
    warnings = {}
    requested_error = None
    for strat in STRATEGIES:
        sparams = _strategy_params(strat, params)
        try:
            plan = _optimise(candidates, distance_miles, params, sparams)
        except InfeasibleRoute as exc:
            plans[strat] = None
            if strat == strategy:
                requested_error = exc
            continue
        t, l, w = _totals_for(plan, distance_miles, params, strat,
                              start_name=start_name,
                              finish_name=finish_name)
        plans[strat] = plan
        totals[strat] = t
        legs[strat] = l
        warnings[strat] = w
    if plans.get(strategy) is None:
        exc = requested_error
        exc.route_tuple = route_tuple
        raise exc
    return {
        "route_tuple": route_tuple,
        "candidates": candidates,
        "plans": plans,
        "totals": totals,
        "legs": legs,
        "warnings": warnings,
        "candidate_count": len(candidates),
    }


def _apply_real_detours(alt, strategy, params, sparams,
                        start_name="Start", finish_name="Destination"):
    """Re-check the selected plan against road-network detours.

    The optimiser's corridor estimates stay the planning model and
    its purchases stay fixed. For POI-verified stops the detour is
    re-measured on the road network (route point → station →
    route point); city-centroid stops keep their estimate (road
    routing to a city centre would measure the wrong destination).
    The plan is re-simulated with the real detours: if every stop
    is still reached with the required fuel, no purchase overflows
    the tank, and the arrival reserve still holds, the real
    detours are adopted for display and planned miles (spend is
    unchanged — purchases are unchanged). If the real detours
    would break feasibility, or a detour lookup fails, the
    estimate plan is returned with ``detour_fallback`` set.

    Returns a final dict: plan, totals, legs, warnings,
    detour_source, detour_fallback, candidates (for marginals).
    """
    plan = alt["plans"][strategy]
    distance_miles = alt["route_tuple"][2]
    estimate = {
        "plan": plan,
        "totals": alt["totals"][strategy],
        "legs": alt["legs"][strategy],
        "warnings": list(alt["warnings"][strategy]),
        "detour_source": "estimate",
        "detour_fallback": False,
        "candidates": alt["candidates"],
    }
    if not plan.stops or not getattr(
            settings, "REAL_DETOURS_ENABLED", True):
        return estimate

    real = {}
    for stop in plan.stops:
        c = stop.candidate
        if c.coordinate_precision != "nominatim":
            continue  # centroid stops keep the corridor estimate
        miles = road_detour_miles(
            (c.route_latitude, c.route_longitude),
            (c.latitude, c.longitude))
        if miles is None:
            estimate["detour_fallback"] = True
            estimate["warnings"].append({
                "code": "detour_estimate_fallback",
                "message": (
                    "Road-network detour unavailable; corridor "
                    "estimate detours are shown."),
            })
            return estimate
        real[str(c.station_id)] = miles
    if not real:
        return estimate

    # Re-simulate the fixed purchases under the real detours.
    tank = params["tank_gallons"]
    mpg = params["mpg"]
    fuel = params["initial_fuel_gallons"]
    prev_mile = 0.0
    stops = []
    feasible = True
    for stop in plan.stops:
        c = stop.candidate
        detour = real.get(str(c.station_id), c.detour_miles)
        half_gal = detour / (2.0 * mpg)
        at_pumps = fuel - (c.mile - prev_mile) / mpg - half_gal
        after = at_pumps + stop.gallons_bought
        if at_pumps < max(0.0, sparams["min_stop_arrival_gallons"]) - 1e-9 \
                or after > tank + 1e-9:
            feasible = False
            break
        stops.append(dataclasses.replace(
            stop,
            candidate=dataclasses.replace(c, detour_miles=detour),
            arrival_fuel_gallons=float(at_pumps)))
        fuel = after - half_gal
        prev_mile = c.mile
    if feasible:
        fuel -= (distance_miles - prev_mile) / mpg
        feasible = fuel >= sparams["arrival_reserve_gallons"] - 1e-9
    if not feasible:
        estimate["detour_fallback"] = True
        estimate["warnings"].append({
            "code": "detour_estimate_fallback",
            "message": (
                "Road-network detours would make this plan "
                "infeasible; corridor estimate detours are shown."),
        })
        return estimate

    miles_driven = distance_miles + sum(
        s.candidate.detour_miles for s in stops)
    adjusted = FuelPlan(
        stops=stops,
        total_cost=sum(s.cost for s in stops),
        gallons_purchased=sum(s.gallons_bought for s in stops),
        gallons_consumed=miles_driven / mpg,
        miles_driven=miles_driven,
        arrival_fuel_gallons=float(fuel),
    )
    totals, legs, warnings = _totals_for(
        adjusted, distance_miles, params, strategy,
        start_name=start_name, finish_name=finish_name)
    candidates = [
        dataclasses.replace(c, detour_miles=real[str(c.station_id)])
        if str(c.station_id) in real else c
        for c in alt["candidates"]
    ]
    return {
        "plan": adjusted,
        "totals": totals,
        "legs": legs,
        "warnings": warnings,
        "detour_source": "road_network",
        "detour_fallback": False,
        "candidates": candidates,
    }


def _marginals_for(final, alt, params, sparams):
    """Per-stop marginal saving: re-plan without that station.

    Returns {station_id: saving_usd or None}. None means the plan is
    infeasible without that stop (it is required for feasibility).
    Re-plans use the final candidate set (road-network detours for
    the chosen stops when applied).
    """
    plan = final["plan"]
    base_cost = plan.total_cost
    marginals = {}
    for stop in plan.stops:
        sid = str(stop.candidate.station_id)
        reduced = [c for c in final["candidates"]
                   if str(c.station_id) != sid]
        try:
            alt_plan = _optimise(
                reduced, alt["route_tuple"][2], params, sparams)
            marginals[sid] = round(alt_plan.total_cost - base_cost, 2)
        except InfeasibleRoute:
            marginals[sid] = None
    return marginals


def _comparison_entry(totals):
    if totals is None:
        return {"feasible": False}
    return {
        "feasible": True,
        "en_route_spend_usd": totals["en_route_spend_usd"],
        "stops": totals["stops"],
        "base_route_miles": totals["base_route_miles"],
        "detour_miles_total": totals["detour_miles_total"],
        "planned_miles": totals["planned_miles"],
        "arrival_fuel_gallons": totals["fuel_remaining_on_arrival_gallons"],
        "objective_usd": totals["objective_usd"],
    }


def _endpoint_payload(text, label, resolved, lat, lng):
    input_type = "coordinates" if parse_coordinates(text) else "place"
    return {
        "query": label if label else text,
        "input_type": input_type,
        "resolved": resolved,
        "latitude": lat,
        "longitude": lng,
    }


def plan_trip(start_text, finish_text, range_miles, mpg, corridor_miles,
              initial_fuel_fraction=1.0, arrival_reserve_gallons=0.0,
              start_label=None, finish_label=None,
              min_stop_arrival_gallons=0.0, min_purchase_gallons=0.0,
              stop_penalty_usd=0.0, exclude_station_ids=(),
              route_index=None, geometry="full", strategy="cheapest",
              arrival_reserve_pct=None, tank_input_mode="range"):
    """Build the full response payload for POST /api/route-fuel/.

    ``arrival_reserve_pct`` is a fraction of the tank (0–1) that
    raises the arrival reserve; Balanced defaults it to 10%.
    """
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy: {strategy}")
    started = time.perf_counter()
    reset_route_call_count()
    geocode_calls = _count_geocode_calls([start_text, finish_text])

    # The two geocodes are independent; run them concurrently (the
    # Nominatim throttle still spaces actual upstream calls).
    with ThreadPoolExecutor(max_workers=2) as pool:
        start_future = pool.submit(_geocode_tagged, start_text, "start")
        finish_future = pool.submit(_geocode_tagged, finish_text, "finish")
        s_lat, s_lng, s_name = start_future.result()
        f_lat, f_lng, f_name = finish_future.result()

    if haversine_miles(s_lat, s_lng, f_lat, f_lng) <= SAME_LOCATION_MILES:
        raise SameLocationError("Start and finish are the same location.")

    # US validation passed in geocoding; the planner additionally
    # needs a contiguous-US road route (AK/HI/PR have no road link
    # to the lower-48 station network).
    for lat, lng, label in ((s_lat, s_lng, "Start"), (f_lat, f_lng, "Finish")):
        if not in_conus(lat, lng):
            raise CoverageError(
                f"{label} location is in the USA but outside the "
                "contiguous-US road network this planner covers "
                "(no routable stations there). Choose a start and "
                "finish in the lower 48 states.")

    tank_gallons = range_miles / mpg
    initial_fuel_gallons = initial_fuel_fraction * tank_gallons
    if initial_fuel_fraction >= 1.0:
        start_text_assumption = "Vehicle starts with a full tank"
    else:
        start_text_assumption = (
            f"Vehicle starts with {initial_fuel_fraction:.0%} of a tank "
            f"({initial_fuel_gallons:.1f} gal)")
    assumption = (
        f"{start_text_assumption}; en_route_spend_usd is money spent "
        "at en-route stops, total_fuel_cost_usd values all fuel burned.")
    sparams = _strategy_params(strategy, {
        "tank_gallons": tank_gallons,
        "arrival_reserve_gallons": arrival_reserve_gallons,
        "arrival_reserve_pct": arrival_reserve_pct,
        "min_stop_arrival_gallons": min_stop_arrival_gallons,
        "min_purchase_gallons": min_purchase_gallons,
        "stop_penalty_usd": stop_penalty_usd,
    })
    if sparams["arrival_reserve_gallons"] > 0:
        assumption += (
            f" Plan must arrive with at least "
            f"{sparams['arrival_reserve_gallons']:g} gal in reserve.")
    if sparams["min_stop_arrival_gallons"] > 0:
        assumption += (
            f" Every stop is reached with at least "
            f"{sparams['min_stop_arrival_gallons']:g} gal on board.")
    if strategy == "balanced":
        assumption += (
            " Balanced strategy: $8 per stop plus $1.00 per detour "
            "mile (detour-time cost) in the objective.")
    elif stop_penalty_usd > 0:
        assumption += (
            f" Stop choice prices each stop at "
            f"${stop_penalty_usd:g} to avoid micro-stops.")
    assumption += (
        " Distances: planned_miles = base_route_miles + "
        "detour_miles_total; chosen stops' detours are re-measured "
        "on the road network when available.")

    excluded_ids = {str(x) for x in (exclude_station_ids or ())}
    params = {
        "range_miles": range_miles,
        "mpg": mpg,
        "corridor_miles": corridor_miles,
        "tank_gallons": tank_gallons,
        "initial_fuel_gallons": initial_fuel_gallons,
        "arrival_reserve_gallons": arrival_reserve_gallons,
        "arrival_reserve_pct": arrival_reserve_pct,
        "min_stop_arrival_gallons": min_stop_arrival_gallons,
        "min_purchase_gallons": min_purchase_gallons,
        "stop_penalty_usd": stop_penalty_usd,
    }
    identity = {
        "start": _endpoint_payload(start_text, start_label, s_name,
                                   s_lat, s_lng),
        "finish": _endpoint_payload(finish_text, finish_label, f_name,
                                    f_lat, f_lng),
        "parameters": {
            "range_miles": range_miles,
            "mpg": mpg,
            "corridor_miles": corridor_miles,
            "tank_gallons": round(tank_gallons, 2),
            "tank_input_mode": tank_input_mode,
            "initial_fuel_fraction": initial_fuel_fraction,
            "initial_fuel_gallons": round(initial_fuel_gallons, 2),
            "arrival_reserve_gallons": arrival_reserve_gallons,
            "arrival_reserve_pct": arrival_reserve_pct,
            "min_stop_arrival_gallons": min_stop_arrival_gallons,
            "min_purchase_gallons": min_purchase_gallons,
            "stop_penalty_usd": stop_penalty_usd,
            "strategy": strategy,
            "strategy_params": {
                "arrival_reserve_gallons":
                    sparams["arrival_reserve_gallons"],
                "min_stop_arrival_gallons":
                    sparams["min_stop_arrival_gallons"],
                "min_purchase_gallons": sparams["min_purchase_gallons"],
                "stop_penalty_usd": (
                    sparams["stop_penalty_usd"]
                    if strategy != "fewest_stops" else "lexicographic"),
                "detour_penalty_usd_per_mile":
                    sparams["detour_penalty_usd_per_mile"],
            },
            "excluded_station_ids": sorted(excluded_ids),
            "assumption": assumption,
        },
    }

    cache_raw = (
        f"{s_lat:.4f},{s_lng:.4f}->{f_lat:.4f},{f_lng:.4f}"
        f"|r{range_miles}|m{mpg}|c{corridor_miles}"
        f"|i{initial_fuel_fraction}|v{arrival_reserve_gallons}"
        f"|vp{arrival_reserve_pct}"
        f"|a{min_stop_arrival_gallons}|p{min_purchase_gallons}"
        f"|s{stop_penalty_usd}|x{','.join(sorted(excluded_ids))}"
    )
    cache_key = "plan5:" + hashlib.sha256(
        cache_raw.encode("utf-8")).hexdigest()[:32]
    cached = cache.get(cache_key)
    cache_status = "hit" if cached else "miss"
    route_cached = cache.get(
        route_cache_key((s_lat, s_lng), (f_lat, f_lng))) is not None
    if cached:
        logger.info("plan cache hit for %s", cache_key)
        computed = cached
    else:
        route_options = get_routes((s_lat, s_lng), (f_lat, f_lng))
        alternatives = []
        first_infeasible = None
        for route_tuple in route_options:
            try:
                alternatives.append(_plan_alternative(
                    route_tuple, params, excluded_ids, strategy,
                    start_name=start_label or s_name,
                    finish_name=finish_label or f_name))
            except InfeasibleRoute as exc:
                if first_infeasible is None:
                    first_infeasible = exc
        if not alternatives:
            exc = first_infeasible
            # A first-segment failure with a partial/empty starting
            # tank is about the starting fuel, not the tank range.
            if exc.from_mile == 0 and initial_fuel_gallons < tank_gallons:
                if initial_fuel_gallons <= 0:
                    message = (
                        "Vehicle starts with no fuel and no fuel station is "
                        "reachable at the start point (mile 0). Increase "
                        "initial_fuel_fraction or start at a station.")
                else:
                    message = (
                        f"Starting fuel ({initial_fuel_gallons:.1f} gal) cannot "
                        f"reach the first station at mile {exc.to_mile:.0f}. "
                        "Increase initial_fuel_fraction.")
                raise InfeasibleRoute(
                    exc.from_mile, exc.to_mile, range_miles,
                    message=message, reason="starting_fuel") from exc
            raise exc
        computed = {"alternatives": alternatives, "finals": {},
                    "marginals": {}}
        cache.set(cache_key, computed)

    alternatives = computed["alternatives"]
    # Selection: explicit route_index wins; otherwise the requested
    # strategy's best alternative (cheapest: lowest spend;
    # fewest-stops: fewest stops then spend; balanced: lowest
    # balanced objective), ties broken by fastest duration.
    durations = [alt["route_tuple"][3] for alt in alternatives]

    def selection_key(i):
        t = alternatives[i]["totals"][strategy]
        if strategy == "fewest_stops":
            return (t["stops"], t["fuel_cost_usd"], durations[i])
        if strategy == "balanced":
            return (t["objective_usd"], durations[i])
        return (t["fuel_cost_usd"], durations[i])

    fastest_index = min(range(len(alternatives)), key=lambda i: durations[i])
    cheapest_index = min(
        range(len(alternatives)),
        key=lambda i: (alternatives[i]["totals"][strategy]["fuel_cost_usd"],
                       durations[i]))
    if route_index is not None and 0 <= route_index < len(alternatives):
        selected_index = route_index
    else:
        selected_index = min(range(len(alternatives)), key=selection_key)
    selected = alternatives[selected_index]

    # Final selected plan: road-network detours + feasibility recheck
    # (cached per alternative + strategy).
    final_key = (selected_index, strategy)
    final = computed["finals"].get(final_key)
    if final is None:
        final = _apply_real_detours(
            selected, strategy, params, sparams,
            start_name=start_label or s_name,
            finish_name=finish_label or f_name)
        computed["finals"][final_key] = final
        cache.set(cache_key, computed)

    # Marginal proof for the selected alternative (cached per index).
    marginals = computed["marginals"].get(final_key)
    if marginals is None:
        marginals = _marginals_for(final, selected, params, sparams)
        computed["marginals"][final_key] = marginals
        cache.set(cache_key, computed)

    # Actual upstream HTTP attempts (route + detour lookups, retries
    # and fallbacks included); fully cached plans make none. An
    # uncached route lookup counts at least one attempt.
    route_calls = route_call_count()
    if cache_status == "miss" and not route_cached:
        route_calls = max(1, route_calls)

    def alt_payload(index, alt, is_selected):
        if is_selected:
            plan = final["plan"]
            totals = final["totals"]
            legs = final["legs"]
            warnings = final["warnings"]
            detour_source = final["detour_source"]
        else:
            plan = alt["plans"][strategy]
            totals = alt["totals"][strategy]
            legs = alt["legs"][strategy]
            warnings = alt["warnings"][strategy]
            detour_source = "estimate"
        tight_in = {l["index"]: l["tight"] for l in legs}
        stops = []
        for i, stop in enumerate(plan.stops):
            marginal = (marginals.get(str(stop.candidate.station_id))
                        if is_selected else "unset")
            stop_source = (
                "road_network"
                if detour_source == "road_network"
                and stop.candidate.coordinate_precision == "nominatim"
                else "estimate")
            stops.append(_stop_payload(
                stop, tank_gallons, marginal,
                detour_source=stop_source,
                tight_leg_in=tight_in.get(i, False)))
        return {
            "index": index,
            "strategy": strategy,
            "distance_miles": round(alt["route_tuple"][2], 1),
            "duration_minutes": round(alt["route_tuple"][3] / 60, 1),
            "en_route_spend_usd": totals["fuel_cost_usd"],
            "stop_count": totals["stops"],
            "is_fastest": index == fastest_index,
            "is_cheapest_fuel": index == cheapest_index,
            "route": _route_payload(alt["route_tuple"], geometry),
            "fuel_stops": stops,
            "legs": legs,
            "warnings": warnings,
            "detour_source": detour_source,
            "detour_fallback": bool(
                is_selected and final["detour_fallback"]),
            "totals": totals,
        }

    selected_payload = alt_payload(selected_index, selected, True)
    comparison = {}
    for strat in STRATEGIES:
        if strat == strategy:
            comparison[strat] = _comparison_entry(final["totals"])
        else:
            comparison[strat] = _comparison_entry(
                selected["totals"].get(strat))
    return {
        **identity,
        "strategy": strategy,
        "strategy_comparison": comparison,
        "route": selected_payload["route"],
        "fuel_stops": selected_payload["fuel_stops"],
        "legs": selected_payload["legs"],
        "warnings": selected_payload["warnings"],
        "detour_source": selected_payload["detour_source"],
        "detour_fallback": selected_payload["detour_fallback"],
        "totals": selected_payload["totals"],
        "alternatives": [
            alt_payload(i, alt, i == selected_index)
            for i, alt in enumerate(alternatives)
        ],
        "selected_route_index": selected_index,
        "meta": {
            "candidate_stations_considered": selected["candidate_count"],
            "alternatives_considered": len(alternatives),
            "cache": cache_status,
            "external_calls": {"geocodes": geocode_calls,
                               "routes": route_calls},
            "price_source": PRICE_SOURCE,
            "response_time_ms": round((time.perf_counter() - started) * 1000),
        },
    }
