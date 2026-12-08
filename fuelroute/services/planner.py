"""End-to-end trip planning: geocode → route(s) → candidates → optimise.

External calls per uncached request: ≤2 geocode lookups (Nominatim,
falling back to the local index and Photon) + 1 routing lookup (OSRM,
falling back to Valhalla; actual HTTP attempts are counted in meta). Everything
else is local (station index + optimiser), which is what keeps
responses fast. Only the computed alternatives are cached (keyed by
rounded coordinates + parameters); start/finish/parameters are
rebuilt from the current request on every response, cache hit or not.

Savings are computed like-for-like: the fill-up baseline simulates
"fill to full at these same stops" (same stop sequence, same initial
fuel), and both plans' leftover arrival fuel is credited at the
plan's weighted-average purchase price before comparing. Comparing
raw spend alone would flatter the optimiser, because the fill-up
plan arrives holding fuel it paid for.
"""
import hashlib
import logging
import time
from concurrent.futures import ThreadPoolExecutor

from django.core.cache import cache

from .geocoding import (
    GeocodeError, geocode_cache_key, geocode_place, parse_coordinates,
)
from .geometry import haversine_miles, simplify_coords
from .optimizer import InfeasibleRoute, plan_fuel_stops, simulate_fillup
from .routing import (
    get_routes, reset_route_call_count, route_call_count, route_cache_key,
)
from .stations import catalogue_mean_price, stations_near_route
from .us_boundary import in_conus

logger = logging.getLogger(__name__)

PRICE_SOURCE = (
    "OPIS dataset supplied with the assignment (observation date and "
    "fuel type not specified; treated as USD/gallon)"
)

# Start/finish resolving closer than this are the same trip endpoint.
SAME_LOCATION_MILES = 1.0


class SameLocationError(Exception):
    """Raised when start and finish are the same place (HTTP 400)."""


class CoverageError(Exception):
    """Raised when an endpoint is in the USA but outside the
    contiguous-US road network this planner covers (HTTP 422)."""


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


def _stop_payload(stop, tank_gallons, marginal_saving_usd="unset"):
    c = stop.candidate
    # API-facing precision labels for the loader's geocode tiers:
    # "nominatim" = the truck stop itself matched in OSM ("poi");
    # "city" = GeoNames city centroid, i.e. approximate ("city_centroid").
    precision = {"nominatim": "poi", "city": "city_centroid"}.get(
        c.coordinate_precision, "unknown")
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
        "mile_marker": round(c.mile, 1),
        "detour_miles_round_trip": round(c.detour_miles, 2),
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


def _plan_alternative(route_tuple, params, excluded_ids):
    """Optimise one route alternative. Returns a computed dict.

    Raises InfeasibleRoute (with the route attached for the 422
    response) when this alternative has no feasible fuel plan.
    """
    polyline, geojson, distance_miles, duration_s, steps = route_tuple
    candidates = [
        c for c in stations_near_route(polyline, params["corridor_miles"])
        if str(c.station_id) not in excluded_ids
    ]
    try:
        plan = plan_fuel_stops(
            candidates, distance_miles, params["range_miles"],
            params["mpg"],
            initial_fuel_gallons=params["initial_fuel_gallons"],
            arrival_reserve_gallons=params["arrival_reserve_gallons"],
            min_stop_arrival_gallons=params["min_stop_arrival_gallons"],
            min_purchase_gallons=params["min_purchase_gallons"],
            stop_penalty_usd=params["stop_penalty_usd"],
        )
    except InfeasibleRoute as exc:
        exc.route_tuple = route_tuple
        raise

    tank_gallons = params["tank_gallons"]
    stops_payload = [_stop_payload(s, tank_gallons) for s in plan.stops]
    gallons_purchased = round(
        sum(s["gallons_bought"] for s in stops_payload), 2)
    # Total is exactly the sum of the rounded per-stop costs.
    fuel_cost = round(sum(s["cost_usd"] for s in stops_payload), 2)
    gallons_consumed = round(plan.gallons_consumed, 2)
    miles_driven = round(plan.miles_driven, 1)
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
        [s.candidate for s in plan.stops], distance_miles,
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
    }
    return {
        "route_tuple": route_tuple,
        "candidates": candidates,
        "plan": plan,
        "stops_payload": stops_payload,
        "totals": totals,
        "candidate_count": len(candidates),
    }


def _marginals_for(computed_alt, params):
    """Per-stop marginal saving: re-plan without that station.

    Returns {station_id: saving_usd or None}. None means the plan is
    infeasible without that stop (it is required for feasibility).
    """
    plan = computed_alt["plan"]
    base_cost = plan.total_cost
    marginals = {}
    for stop in plan.stops:
        sid = str(stop.candidate.station_id)
        reduced = [c for c in computed_alt["candidates"]
                   if str(c.station_id) != sid]
        try:
            alt_plan = plan_fuel_stops(
                reduced,
                computed_alt["route_tuple"][2],
                params["range_miles"], params["mpg"],
                initial_fuel_gallons=params["initial_fuel_gallons"],
                arrival_reserve_gallons=params["arrival_reserve_gallons"],
                min_stop_arrival_gallons=params["min_stop_arrival_gallons"],
                min_purchase_gallons=params["min_purchase_gallons"],
                stop_penalty_usd=params["stop_penalty_usd"],
            )
            marginals[sid] = round(alt_plan.total_cost - base_cost, 2)
        except InfeasibleRoute:
            marginals[sid] = None
    return marginals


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
              route_index=None, geometry="full"):
    """Build the full response payload for POST /api/route-fuel/."""
    started = time.perf_counter()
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
    if arrival_reserve_gallons > 0:
        assumption += (
            f" Plan must arrive with at least "
            f"{arrival_reserve_gallons:g} gal in reserve.")
    if min_stop_arrival_gallons > 0:
        assumption += (
            f" Every stop is reached with at least "
            f"{min_stop_arrival_gallons:g} gal on board.")
    if stop_penalty_usd > 0:
        assumption += (
            f" Stop choice prices each stop at "
            f"${stop_penalty_usd:g} to avoid micro-stops.")

    excluded_ids = {str(x) for x in (exclude_station_ids or ())}
    params = {
        "range_miles": range_miles,
        "mpg": mpg,
        "corridor_miles": corridor_miles,
        "tank_gallons": tank_gallons,
        "initial_fuel_gallons": initial_fuel_gallons,
        "arrival_reserve_gallons": arrival_reserve_gallons,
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
            "initial_fuel_fraction": initial_fuel_fraction,
            "initial_fuel_gallons": round(initial_fuel_gallons, 2),
            "arrival_reserve_gallons": arrival_reserve_gallons,
            "min_stop_arrival_gallons": min_stop_arrival_gallons,
            "min_purchase_gallons": min_purchase_gallons,
            "stop_penalty_usd": stop_penalty_usd,
            "excluded_station_ids": sorted(excluded_ids),
            "assumption": assumption,
        },
    }

    cache_raw = (
        f"{s_lat:.4f},{s_lng:.4f}->{f_lat:.4f},{f_lng:.4f}"
        f"|r{range_miles}|m{mpg}|c{corridor_miles}"
        f"|i{initial_fuel_fraction}|v{arrival_reserve_gallons}"
        f"|a{min_stop_arrival_gallons}|p{min_purchase_gallons}"
        f"|s{stop_penalty_usd}|x{','.join(sorted(excluded_ids))}"
    )
    cache_key = "plan4:" + hashlib.sha256(
        cache_raw.encode("utf-8")).hexdigest()[:32]
    cached = cache.get(cache_key)
    cache_status = "hit" if cached else "miss"
    route_calls = 0
    if cached:
        logger.info("plan cache hit for %s", cache_key)
        computed = cached
    else:
        route_cached = cache.get(
            route_cache_key((s_lat, s_lng), (f_lat, f_lng))) is not None
        reset_route_call_count()
        route_options = get_routes((s_lat, s_lng), (f_lat, f_lng))
        # Actual upstream HTTP attempts (retries + fallback included);
        # a route-cache hit makes none.
        route_calls = 0 if route_cached else max(1, route_call_count())
        alternatives = []
        first_infeasible = None
        for route_tuple in route_options:
            try:
                alternatives.append(
                    _plan_alternative(route_tuple, params, excluded_ids))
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
        computed = {"alternatives": alternatives, "marginals": {}}
        cache.set(cache_key, computed)

    alternatives = computed["alternatives"]
    # Selection: explicit route_index wins; otherwise cheapest fuel
    # (lowest en-route spend), ties broken by fastest duration.
    durations = [alt["route_tuple"][3] for alt in alternatives]
    spends = [alt["totals"]["fuel_cost_usd"] for alt in alternatives]
    fastest_index = min(range(len(alternatives)), key=lambda i: durations[i])
    cheapest_index = min(
        range(len(alternatives)), key=lambda i: (spends[i], durations[i]))
    if route_index is not None and 0 <= route_index < len(alternatives):
        selected_index = route_index
    else:
        selected_index = cheapest_index
    selected = alternatives[selected_index]

    # Marginal proof for the selected alternative (cached per index).
    marginals = computed["marginals"].get(selected_index)
    if marginals is None:
        marginals = _marginals_for(selected, params)
        computed["marginals"][selected_index] = marginals
        cache.set(cache_key, computed)

    def alt_payload(index, alt, with_marginals):
        stops = []
        for stop in alt["plan"].stops:
            marginal = (marginals.get(str(stop.candidate.station_id))
                        if with_marginals else "unset")
            stops.append(_stop_payload(stop, tank_gallons, marginal))
        return {
            "index": index,
            "distance_miles": round(alt["route_tuple"][2], 1),
            "duration_minutes": round(alt["route_tuple"][3] / 60, 1),
            "en_route_spend_usd": alt["totals"]["fuel_cost_usd"],
            "stop_count": alt["totals"]["stops"],
            "is_fastest": index == fastest_index,
            "is_cheapest_fuel": index == cheapest_index,
            "route": _route_payload(alt["route_tuple"], geometry),
            "fuel_stops": stops,
            "totals": alt["totals"],
        }

    selected_payload = alt_payload(selected_index, selected, True)
    return {
        **identity,
        "route": selected_payload["route"],
        "fuel_stops": selected_payload["fuel_stops"],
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
