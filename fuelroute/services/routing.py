"""Driving routes via the public OSRM router (OpenStreetMap data).

Exactly one OSRM call per uncached request. Responses are cached by
rounded coordinates, so repeat requests make zero external calls.
OSRM public instance fair use: reasonable request volume, no bulk use.
"""
import logging

from django.conf import settings
from django.core.cache import cache

from .geometry import RoutePolyline, decimate
from .upstream import UpstreamError, get_json

logger = logging.getLogger(__name__)

METERS_PER_MILE = 1609.344


class RoutingError(Exception):
    """Raised when OSRM cannot produce a route (HTTP 422)."""


def route_cache_key(start_latlng, finish_latlng):
    """Cache key for a route lookup (planner uses it to count calls)."""
    (s_lat, s_lng), (f_lat, f_lng) = start_latlng, finish_latlng
    return f"osrm:{s_lat:.4f},{s_lng:.4f}->{f_lat:.4f},{f_lng:.4f}"


def get_route(start_latlng, finish_latlng):
    """Return (RoutePolyline, geojson_linestring, distance_miles, duration_s).

    Raises RoutingError if no driving route exists between the points,
    UpstreamError if the routing service is unavailable or malformed.
    """
    (s_lat, s_lng), (f_lat, f_lng) = start_latlng, finish_latlng
    key = route_cache_key(start_latlng, finish_latlng)
    cached = cache.get(key)
    if cached:
        logger.debug("route cache hit for %s", key)
        return cached

    url = (
        f"{settings.OSRM_BASE_URL}/route/v1/driving/"
        f"{s_lng},{s_lat};{f_lng},{f_lat}"
    )
    _status, payload = get_json(
        url,
        params={"overview": "full", "geometries": "geojson", "steps": "false"},
        headers={"User-Agent": settings.HTTP_USER_AGENT},
        timeout=30,
        service="Routing",
    )

    if not isinstance(payload, dict):
        logger.warning("routing payload is not an object: %r", type(payload))
        raise UpstreamError("Routing service returned a malformed response.")
    if payload.get("code") != "Ok" or not payload.get("routes"):
        raise RoutingError("No driving route found between the two locations.")

    try:
        route = payload["routes"][0]
        distance_miles = route["distance"] / METERS_PER_MILE
        duration_s = route["duration"]
        # GeoJSON coordinates are [lng, lat]; our geometry helpers use (lat, lng).
        coords = [(lat, lng) for lng, lat in route["geometry"]["coordinates"]]
        if len(coords) < 2:
            raise ValueError("route geometry has fewer than 2 points")
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("routing result malformed: %s", exc)
        raise UpstreamError(
            "Routing service returned a malformed response.") from exc

    polyline = RoutePolyline(decimate(coords, 1.0), total_miles=distance_miles)
    geojson = route["geometry"]  # full-resolution LineString for map rendering

    result = (polyline, geojson, distance_miles, duration_s)
    cache.set(key, result)
    return result
