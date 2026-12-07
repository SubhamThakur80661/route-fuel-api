"""Place-name geocoding via Nominatim (OpenStreetMap).

Runtime use is limited to resolving the user's start/finish text (at most
two lookups per request, both cached for 24h). Station geocoding happens
offline in the ``load_stations`` management command — never at request time.

Coordinates are validated against a bundled coarse USA boundary
(``us_boundary``): raw "lat,lng" input and geocoded results outside the
USA are rejected (the assignment scope is US routes only).

Nominatim fair use: max 1 request/second, valid User-Agent, no bulk
geocoding against the public instance beyond cached one-off lookups. A
process-wide throttle enforces the 1 req/s spacing across threads.

Autocomplete (``suggest_places``) queries the local place index first
(``places`` — prefix + population ranking) and only falls back to
Nominatim when the index has fewer than 3 hits.
"""
import hashlib
import logging
import re
import threading
import time

from django.conf import settings
from django.core.cache import cache

from .upstream import UpstreamError, get_json
from .us_boundary import in_usa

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


def _hashed_key(prefix, text):
    """Cache key without spaces/commas (Memcached-safe, no warnings)."""
    digest = hashlib.sha256(text.strip().lower().encode("utf-8")).hexdigest()
    return f"{prefix}:{digest[:32]}"


class GeocodeError(Exception):
    """Raised when a place cannot be resolved to coordinates (HTTP 400).

    ``field`` names the request field that failed ("start"/"finish")
    when the planner tags it, so the API can point at the right input.
    """

    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def parse_coordinates(text):
    """Return (lat, lng) if ``text`` is a 'lat,lng' pair, else None."""
    m = _COORD_RE.match(text or "")
    if not m:
        return None
    lat, lng = float(m.group(1)), float(m.group(2))
    if -90 <= lat <= 90 and -180 <= lng <= 180:
        return lat, lng
    return None


def geocode_cache_key(text):
    """Cache key for a place-name lookup.

    Returns None for raw 'lat,lng' input, which never calls upstream —
    the planner uses this to count actual external geocode calls.
    """
    if _COORD_RE.match(text or ""):
        return None
    return _hashed_key("geocode", text)


def geocode_place(text):
    """Resolve a place name (or 'lat,lng') to (lat, lng, display_name).

    Results are cached; repeat lookups cost no external calls.
    Raises GeocodeError if no US location matches, UpstreamError if the
    geocoding service is unavailable or returns a malformed payload.
    """
    coords = parse_coordinates(text)
    if coords:
        if not in_usa(*coords):
            raise GeocodeError(
                f"Coordinates '{text.strip()}' are outside the USA; "
                "this service only plans routes within the USA."
            )
        return coords[0], coords[1], f"{coords[0]}, {coords[1]}"
    if _COORD_RE.match(text or ""):
        # 'lat,lng'-shaped but not a valid earth coordinate pair, so it
        # cannot be inside the USA either.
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
    if not in_usa(value[0], value[1]):
        raise GeocodeError(f"Could not find a US location matching '{text}'.")
    cache.set(key, value)
    return value


SUGGEST_MIN_QUERY_LEN = 3
SUGGEST_CACHE_TIMEOUT_S = 60 * 60  # 1h: place names change slowly
SUGGEST_LIMIT = 5
SUGGEST_LOCAL_MIN_HITS = 3  # below this, merge Nominatim results

_STATE_NAME_TO_CODE = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT",
    "delaware": "DE", "district of columbia": "DC", "florida": "FL",
    "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL",
    "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY",
    "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT",
    "nebraska": "NE", "nevada": "NV", "new hampshire": "NH",
    "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH",
    "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA",
    "puerto rico": "PR", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}


def _nominatim_suggestions(text):
    """Nominatim fallback suggestions in the local index's shape."""
    _status, results = get_json(
        f"{settings.NOMINATIM_BASE_URL}/search",
        params={
            "q": text,
            "format": "jsonv2",
            "limit": 5,
            "countrycodes": "us",
            "addressdetails": 1,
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
            lat = round(float(item["lat"]), 6)
            lng = round(float(item["lon"]), 6)
        except (KeyError, TypeError, ValueError):
            continue  # skip malformed entries, keep the rest
        if not in_usa(lat, lng):
            continue
        address = item.get("address") or {}
        name = (address.get("city") or address.get("town")
                or address.get("village") or item.get("name")
                or (item.get("display_name") or text).split(",")[0].strip())
        state = _STATE_NAME_TO_CODE.get(
            (address.get("state") or "").strip().lower(), "")
        label = f"{name}, {state}" if state else name
        suggestions.append({
            "name": name, "state": state, "label": label,
            "lat": lat, "lng": lng, "type": "place",
        })
    return suggestions


def suggest_places(query):
    """Return up to 5 ranked US place suggestions for autocomplete.

    Each item is {"name", "state", "label", "lat", "lng", "type"}.
    The local place index (prefix + population ranking) answers
    first; Nominatim results are merged in only when the index has
    fewer than 3 hits. Queries shorter than 3 characters return []
    without any lookup. Merged results are cached for 1h.
    """
    text = (query or "").strip()
    if len(text) < SUGGEST_MIN_QUERY_LEN:
        return []

    key = _hashed_key("suggest", text)
    cached = cache.get(key)
    if cached is not None:
        return cached

    from .places import search_places

    suggestions = search_places(text, limit=SUGGEST_LIMIT)
    if len(suggestions) < SUGGEST_LOCAL_MIN_HITS:
        seen = {(s["name"].lower(), s["state"]) for s in suggestions}
        for extra in _nominatim_suggestions(text):
            marker = (extra["name"].lower(), extra["state"])
            if marker in seen:
                continue
            seen.add(marker)
            suggestions.append(extra)
            if len(suggestions) >= SUGGEST_LIMIT:
                break
    cache.set(key, suggestions, timeout=SUGGEST_CACHE_TIMEOUT_S)
    return suggestions
