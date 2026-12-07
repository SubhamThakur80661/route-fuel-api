"""Place-name geocoding via Nominatim (OpenStreetMap).

Runtime use is limited to resolving the user's start/finish text (at most
two lookups per request, both cached for 24h). Station geocoding happens
offline in the ``load_stations`` management command — never at request time.

Nominatim fair use: max 1 request/second, valid User-Agent, no bulk
geocoding against the public instance beyond cached one-off lookups. A
process-wide throttle enforces the 1 req/s spacing across threads.
"""
import logging
import re
import threading
import time

from django.conf import settings
from django.core.cache import cache

from .upstream import UpstreamError, get_json

logger = logging.getLogger(__name__)

_COORD_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")

_throttle_lock = threading.Lock()
_last_call_at = 0.0
_MIN_INTERVAL_S = 1.0


def _throttle():
    """Block until at least 1.0s has passed since the previous call."""
    global _last_call_at
    with _throttle_lock:
        wait = _last_call_at + _MIN_INTERVAL_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_call_at = time.monotonic()


class GeocodeError(Exception):
    """Raised when a place cannot be resolved to coordinates (HTTP 400)."""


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
    Raises GeocodeError if no US location matches, UpstreamError if the
    geocoding service is unavailable or returns a malformed payload.
    """
    coords = parse_coordinates(text)
    if coords:
        return coords[0], coords[1], f"{coords[0]}, {coords[1]}"

    key = f"geocode:{text.strip().lower()}"
    cached = cache.get(key)
    if cached:
        logger.debug("geocode cache hit for %r", text)
        return cached

    _status, results = get_json(
        f"{settings.NOMINATIM_BASE_URL}/search",
        params={
            "q": text,
            "format": "jsonv2",
            "limit": 1,
            "countrycodes": "us",  # assignment scope: routes within the USA
        },
        headers={"User-Agent": settings.HTTP_USER_AGENT},
        timeout=15,
        throttle=_throttle,
        service="Geocoding",
    )

    if not isinstance(results, list):
        logger.warning("geocoding payload is not a list: %r", type(results))
        raise UpstreamError("Geocoding service returned a malformed response.")
    if not results:
        raise GeocodeError(f"Could not find a US location matching '{text}'.")

    try:
        top = results[0]
        value = (float(top["lat"]), float(top["lon"]),
                 top.get("display_name", text))
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("geocoding result malformed: %s", exc)
        raise UpstreamError(
            "Geocoding service returned a malformed response.") from exc
    cache.set(key, value)
    return value
