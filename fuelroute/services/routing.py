"""Driving routes via the public OSRM router (OpenStreetMap data).

Exactly one OSRM call per uncached request. Responses are cached by
rounded coordinates, so repeat requests make zero external calls.
OSRM public instance fair use: reasonable request volume, no bulk use.
"""
import requests
from django.conf import settings
from django.core.cache import cache

from .geometry import RoutePolyline, decimate

METERS_PER_MILE = 1609.344


class RoutingError(Exception):
    """Raised when OSRM cannot produce a route."""


def get_route(start_latlng, finish_latlng):
    """Return (RoutePolyline, geojson_linestring, distance_miles, duration_s).

    Raises RoutingError if no driving route exists between the points.
    """
    (s_lat, s_lng), (f_lat, f_lng) = start_latlng, finish_latlng
    key = f"osrm:{s_lat:.4f},{s_lng:.4f}->{f_lat:.4f},{f_lng:.4f}"
    cached = cache.get(key)
    if cached:
        return cached

    url = (
        f"{settings.OSRM_BASE_URL}/route/v1/driving/"
        f"{s_lng},{s_lat};{f_lng},{f_lat}"
    )
    try:
        resp = requests.get(
            url,
            params={"overview": "full", "geometries": "geojson", "steps": "false"},
            headers={"User-Agent": settings.HTTP_USER_AGENT},
            timeout=30,
        )
        resp.raise_for_status()
        payload = resp.json()
    except requests.RequestException as exc:
        raise RoutingError(f"Routing service unavailable: {exc}") from exc

    if payload.get("code") != "Ok" or not payload.get("routes"):
        raise RoutingError("No driving route found between the two locations.")

    route = payload["routes"][0]
    distance_miles = route["distance"] / METERS_PER_MILE
    duration_s = route["duration"]
    # GeoJSON coordinates are [lng, lat]; our geometry helpers use (lat, lng).
    coords = [(lat, lng) for lng, lat in route["geometry"]["coordinates"]]
    polyline = RoutePolyline(decimate(coords, 1.0), total_miles=distance_miles)
    geojson = route["geometry"]  # full-resolution LineString for map rendering

    result = (polyline, geojson, distance_miles, duration_s)
    cache.set(key, result)
    return result
