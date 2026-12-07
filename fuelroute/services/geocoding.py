"""Place-name geocoding via Nominatim (OpenStreetMap).

Runtime use is limited to resolving the user's start/finish text (at most
two lookups per request, both cached for 24h). Station geocoding happens
offline in the ``load_stations`` management command — never at request time.

Nominatim fair use: max 1 request/second, valid User-Agent, no bulk
geocoding against the public instance beyond cached one-off lookups.
"""
import re

import requests
from django.conf import settings
from django.core.cache import cache

_COORD_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")


class GeocodeError(Exception):
    """Raised when a place cannot be resolved to coordinates."""


def parse_coordinates(text):
    """Return (lat, lng) if ``text`` is a 'lat,lng' pair, else None."""
    m = _COORD_RE.match(text or "")
    if not m:
        return None
    lat, lng = float(m.group(1)), float(m.group(2))
    if -90 <= lat <= 90 and -180 <= lng <= 180:
        return lat, lng
    return None


def geocode_place(text):
    """Resolve a place name (or 'lat,lng') to (lat, lng, display_name).

    Results are cached; repeat lookups cost no external calls.
    """
    coords = parse_coordinates(text)
    if coords:
        return coords[0], coords[1], f"{coords[0]}, {coords[1]}"

    key = f"geocode:{text.strip().lower()}"
    cached = cache.get(key)
    if cached:
        return cached

    try:
        resp = requests.get(
            f"{settings.NOMINATIM_BASE_URL}/search",
            params={
                "q": text,
                "format": "jsonv2",
                "limit": 1,
                "countrycodes": "us",  # assignment scope: routes within the USA
            },
            headers={"User-Agent": settings.HTTP_USER_AGENT},
            timeout=15,
        )
        resp.raise_for_status()
        results = resp.json()
    except requests.RequestException as exc:
        raise GeocodeError(f"Geocoding service unavailable: {exc}") from exc

    if not results:
        raise GeocodeError(f"Could not find a US location matching '{text}'.")

    top = results[0]
    value = (float(top["lat"]), float(top["lon"]), top.get("display_name", text))
    cache.set(key, value)
    return value
