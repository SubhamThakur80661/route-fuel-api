"""End-to-end trip planning: geocode → route → candidates → optimise.

External calls per uncached request: ≤2 Nominatim geocodes + 1 OSRM route.
Everything else is local (station index + optimiser), which is what keeps
responses fast. Results are cached by rounded coordinates + parameters.
"""
import time

from django.core.cache import cache

from .geocoding import geocode_place
from .optimizer import plan_fuel_stops
from .routing import get_route
from .stations import stations_near_route


def _stop_payload(stop, mpg):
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
        "fuel_on_arrival_gallons": round(stop.arrival_fuel_gallons, 2),
    }


def plan_trip(start_text, finish_text, range_miles, mpg, corridor_miles):
    """Build the full response payload for POST /api/route-fuel/."""
    started = time.perf_counter()

    s_lat, s_lng, s_name = geocode_place(start_text)
    f_lat, f_lng, f_name = geocode_place(finish_text)

    cache_key = (
        f"plan:{s_lat:.4f},{s_lng:.4f}->{f_lat:.4f},{f_lng:.4f}"
        f"|r{range_miles}|m{mpg}|c{corridor_miles}"
    )
    cached = cache.get(cache_key)
    if cached:
        cached = dict(cached)
        cached["meta"] = {**cached["meta"], "cache": "hit",
                          "response_time_ms": round((time.perf_counter() - started) * 1000)}
        return cached

    polyline, geojson, distance_miles, duration_s = get_route(
        (s_lat, s_lng), (f_lat, f_lng)
    )
    candidates = stations_near_route(polyline, corridor_miles)
    plan = plan_fuel_stops(candidates, distance_miles, range_miles, mpg)

    payload = {
        "start": {"query": start_text, "resolved": s_name,
                  "latitude": s_lat, "longitude": s_lng},
        "finish": {"query": finish_text, "resolved": f_name,
                   "latitude": f_lat, "longitude": f_lng},
        "parameters": {
            "range_miles": range_miles,
            "mpg": mpg,
            "corridor_miles": corridor_miles,
            "tank_gallons": round(range_miles / mpg, 2),
            "assumption": "Vehicle starts with a full tank; total cost is "
                          "money spent at en-route stops.",
        },
        "route": {
            "distance_miles": round(distance_miles, 1),
            "duration_hours": round(duration_s / 3600, 2),
            "geojson": {"type": "Feature",
                        "properties": {"name": "driving route"},
                        "geometry": geojson},
        },
        "fuel_stops": [_stop_payload(s, mpg) for s in plan.stops],
        "totals": {
            "stops": len(plan.stops),
            "miles_driven_incl_detours": round(plan.miles_driven, 1),
            "gallons_purchased": round(plan.gallons_purchased, 2),
            "gallons_consumed": round(plan.gallons_consumed, 2),
            "fuel_cost_usd": round(plan.total_cost, 2),
            "fuel_remaining_on_arrival_gallons": round(plan.arrival_fuel_gallons, 2),
        },
        "meta": {
            "candidate_stations_considered": len(candidates),
            "cache": "miss",
            "response_time_ms": round((time.perf_counter() - started) * 1000),
        },
    }
    cache.set(cache_key, payload)
    return payload
