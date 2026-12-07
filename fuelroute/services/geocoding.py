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

# Loose bounding box for the USA (covers AK/HI/PR): raw "lat,lng" input
# outside it is rejected, since the assignment scope is US routes only.
US_BBOX_LAT = (15.0, 72.0)
US_BBOX_LNG = (-180.0, -60.0)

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


def _in_us_bbox(lat, lng):
    return US_BBOX_LAT[0] <= lat <= US_BBOX_LAT[1] and \
        US_BBOX_LNG[0] <= lng <= US_BBOX_LNG[1]


def geocode_cache_key(text):
    """Cache key for a place-name lookup.

    Returns None for raw 'lat,lng' input, which never calls upstream —
    the planner uses this to count actual external geocode calls.
    """
    if _COORD_RE.match(text or ""):
        return None
    return f"geocode:{text.strip().lower()}"


def geocode_place(text):
    """Resolve a place name (or 'lat,lng') to (lat, lng, display_name).

    Results are cached; repeat lookups cost no external calls.
    Raises GeocodeError if no US location matches, UpstreamError if the
    geocoding service is unavailable or returns a malformed payload.
    """
    coords = parse_coordinates(text)
    if coords:
        if not _in_us_bbox(*coords):
            raise GeocodeError(
                f"Coordinates '{text.strip()}' are outside the USA; "
                "this service only plans routes within the USA."
            )
        return coords[0], coords[1], f"{coords[0]}, {coords[1]}"
    if _COORD_RE.match(text or ""):
        # 'lat,lng'-shaped but not a valid earth coordinate pair, so it
        # cannot be inside the US bounding box either.
        raise GeocodeError(
            f"Coordinates '{text.strip()}' are outside the USA; "
            "this service only plans routes within the USA."
        )

    key = geocode_cache_key(text)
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


SUGGEST_MIN_QUERY_LEN = 3
SUGGEST_CACHE_TIMEOUT_S = 60 * 60  # 1h: place names change slowly


def suggest_places(query):
    """Return up to 5 US place suggestions for an autocomplete query.

    Returns [{"label": ..., "lat": ..., "lng": ...}]. Queries shorter
    than 3 characters return [] without an upstream call. Results are
    cached for 1h and share the Nominatim 1 req/s throttle.
    """
    text = (query or "").strip()
    if len(text) < SUGGEST_MIN_QUERY_LEN:
        return []

    key = f"suggest:{text.lower()}"
    cached = cache.get(key)
    if cached is not None:
        return cached

    _status, results = get_json(
        f"{settings.NOMINATIM_BASE_URL}/search",
        params={
            "q": text,
            "format": "jsonv2",
            "limit": 5,
            "countrycodes": "us",
        },
        headers={"User-Agent": settings.HTTP_USER_AGENT},
        timeout=15,
        throttle=_throttle,
        service="Geocoding",
    )
    if not isinstance(results, list):
        logger.warning("suggest payload is not a list: %r", type(results))
        raise UpstreamError("Geocoding service returned a malformed response.")

    suggestions = []
    for item in results:
        try:
            suggestions.append({
                "label": item.get("display_name", text),
                "lat": round(float(item["lat"]), 6),
                "lng": round(float(item["lon"]), 6),
            })
        except (KeyError, TypeError, ValueError):
            continue  # skip malformed entries, keep the rest
    cache.set(key, suggestions, timeout=SUGGEST_CACHE_TIMEOUT_S)
    return suggestions
