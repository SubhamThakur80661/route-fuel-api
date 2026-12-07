"""End-to-end trip planning: geocode → route → candidates → optimise.

External calls per uncached request: ≤2 Nominatim geocodes + 1 OSRM route.
Everything else is local (station index + optimiser), which is what keeps
responses fast. Only the route/stops/totals are cached (keyed by rounded
coordinates + parameters); start/finish/parameters are rebuilt from the
current request on every response, cache hit or not.
"""
import logging
import time
from concurrent.futures import ThreadPoolExecutor

from django.core.cache import cache

from .geocoding import geocode_cache_key, geocode_place
from .geometry import haversine_miles
from .optimizer import plan_fuel_stops
from .routing import get_route, route_cache_key
from .stations import catalogue_mean_price, stations_near_route

logger = logging.getLogger(__name__)

PRICE_SOURCE = (
    "OPIS dataset supplied with the assignment (observation date and "
    "fuel type not specified; treated as USD/gallon)"
)

# Start/finish resolving closer than this are the same trip endpoint.
SAME_LOCATION_MILES = 1.0


class SameLocationError(Exception):
    """Raised when start and finish are the same place (HTTP 400)."""


def _count_geocode_calls(texts):
    """Upstream geocode calls these texts will make (0 for cached/coords).

    Counted from cache state before the lookups run: raw coordinates
    never call upstream, and a cached place name costs no call.
    """
    keys = set()
    for text in texts:
        key = geocode_cache_key(text)
        if key is not None and cache.get(key) is None:
            keys.add(key)
    return len(keys)


def _stop_payload(stop):
    c = stop.candidate
    return {
        "name": c.name,
        "city": c.city,
        "state": c.state,
        "opis_id": c.station_id,
        "latitude": round(c.latitude, 6),
        "longitude": round(c.longitude, 6),
        "mile_marker": round(c.mile, 1),
        "detour_miles_round_trip": round(c.detour_miles, 2),
        "price_per_gallon": round(c.price, 4),
        "gallons_bought": round(stop.gallons_bought, 2),
        "cost_usd": round(stop.cost, 2),
        "fuel_on_arrival_gallons": round(stop.arrival_fuel_gallons, 2) + 0.0,
    }


def plan_trip(start_text, finish_text, range_miles, mpg, corridor_miles):
    """Build the full response payload for POST /api/route-fuel/."""
    started = time.perf_counter()
    geocode_calls = _count_geocode_calls([start_text, finish_text])

    # The two geocodes are independent; run them concurrently (the
    # Nominatim throttle still spaces actual upstream calls).
    with ThreadPoolExecutor(max_workers=2) as pool:
        start_future = pool.submit(geocode_place, start_text)
        finish_future = pool.submit(geocode_place, finish_text)
        s_lat, s_lng, s_name = start_future.result()
        f_lat, f_lng, f_name = finish_future.result()

    if haversine_miles(s_lat, s_lng, f_lat, f_lng) <= SAME_LOCATION_MILES:
        raise SameLocationError("Start and finish are the same location.")

    identity = {
        "start": {"query": start_text, "resolved": s_name,
                  "latitude": s_lat, "longitude": s_lng},
        "finish": {"query": finish_text, "resolved": f_name,
                   "latitude": f_lat, "longitude": f_lng},
        "parameters": {
            "range_miles": range_miles,
            "mpg": mpg,
            "corridor_miles": corridor_miles,
            "tank_gallons": round(range_miles / mpg, 2),
            "assumption": "Vehicle starts with a full tank; fuel_cost_usd "
                          "is money spent at en-route stops, "
                          "consumption_cost_usd values all fuel burned.",
        },
    }

    cache_key = (
        f"plan:{s_lat:.4f},{s_lng:.4f}->{f_lat:.4f},{f_lng:.4f}"
        f"|r{range_miles}|m{mpg}|c{corridor_miles}"
    )
    cached = cache.get(cache_key)
    if cached:
        logger.info("plan cache hit for %s", cache_key)
        return {
            **identity,
            "route": cached["route"],
            "fuel_stops": cached["fuel_stops"],
            "totals": cached["totals"],
            "meta": {
                "candidate_stations_considered":
                    cached["meta"]["candidate_stations_considered"],
                "cache": "hit",
                "external_calls": {"geocodes": geocode_calls, "routes": 0},
                "price_source": PRICE_SOURCE,
                "response_time_ms": round((time.perf_counter() - started) * 1000),
            },
        }

    route_calls = 0 if cache.get(
        route_cache_key((s_lat, s_lng), (f_lat, f_lng))) is not None else 1
    polyline, geojson, distance_miles, duration_s, steps = get_route(
        (s_lat, s_lng), (f_lat, f_lng)
    )
    candidates = stations_near_route(polyline, corridor_miles)
    plan = plan_fuel_stops(candidates, distance_miles, range_miles, mpg)

    stops_payload = [_stop_payload(s) for s in plan.stops]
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
    computed = {
        "route": {
            "distance_miles": round(distance_miles, 1),
            "duration_hours": round(duration_s / 3600, 2),
            "geojson": {"type": "Feature",
                        "properties": {"name": "driving route"},
                        "geometry": geojson},
            "steps": steps,
        },
        "fuel_stops": stops_payload,
        "totals": {
            "stops": len(plan.stops),
            "miles_driven_incl_detours": miles_driven,
            "gallons_purchased": gallons_purchased,
            "gallons_consumed": gallons_consumed,
            "fuel_cost_usd": fuel_cost,
            "consumption_cost_usd": consumption_cost,
            "cost_per_mile_usd": cost_per_mile,
            "fuel_remaining_on_arrival_gallons": round(
                plan.arrival_fuel_gallons, 2) + 0.0,
        },
        "meta": {
            "candidate_stations_considered": len(candidates),
        },
    }
    cache.set(cache_key, computed)
    return {
        **identity,
        **computed,
        "meta": {
            **computed["meta"],
            "cache": "miss",
            "external_calls": {"geocodes": geocode_calls, "routes": route_calls},
            "price_source": PRICE_SOURCE,
            "response_time_ms": round((time.perf_counter() - started) * 1000),
        },
    }
