"""Place-name geocoding: Nominatim, then local index, then Photon.

Runtime use is limited to resolving the user's start/finish text (at most
two lookups per request, both cached for 24h). Station geocoding happens
offline in the ``load_stations`` management command — never at request time.

Resolution order: raw coordinates, cache, Nominatim, a strict exact
match in the local place index (``places.exact_place`` — keeps
"Dallas, TX" resolvable offline), then Photon. Nominatim answers
first on the healthy path so its coordinates stay authoritative.
Coordinates are validated against a bundled coarse USA boundary
(``us_boundary``): raw "lat,lng" input and geocoded results outside
the USA are rejected (the assignment scope is US routes only).

Nominatim fair use: max 1 request/second, valid User-Agent, no bulk
geocoding against the public instance beyond cached one-off lookups. A
process-wide throttle enforces the 1 req/s spacing across threads.

Autocomplete (``suggest_places``) queries the local place index first
(``places`` — prefix + population ranking) and only falls back to
Nominatim (then Photon) when the index has fewer than 3 hits.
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


def _parse_place_text(text):
    """Split 'Name, ST' / 'Name, State Name' / 'Name' for local lookup."""
    parts = [p.strip() for p in (text or "").split(",") if p.strip()]
    if not parts:
        return "", None
    name = parts[0]
    state_code = None
    if len(parts) > 1:
        tail = parts[-1]
        if len(tail) == 2 and tail.upper() in _STATE_NAME_TO_CODE.values():
            state_code = tail.upper()
        else:
            state_code = _STATE_NAME_TO_CODE.get(tail.lower())
    return name, state_code


def local_place_match(text):
    """Strict local-index geocode for ``text``, or None.

    Returns (lat, lng, display_name) for an unambiguous exact match
    ("Dallas, TX", "Chicago"); ambiguous or unknown names return None
    so a real geocoder decides. Never raises — a broken local index
    must not take geocoding down with it. The planner uses this to
    count actual external geocode calls (a local hit costs none).
    """
    if _COORD_RE.match(text or ""):
        return None
    try:
        from .places import exact_place

        name, state_code = _parse_place_text(text)
        place = exact_place(name, state_code)
    except Exception:
        logger.warning("local place lookup failed", exc_info=True)
        return None
    if place is None or not in_usa(place["lat"], place["lng"]):
        return None
    return place["lat"], place["lng"], f"{place['label']}, USA"


def _nominatim_geocode(text):
    """Nominatim lookup -> (lat, lng, display_name) or None if no match.

    Raises UpstreamError when Nominatim is unavailable or malformed.
    """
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
        return None

    try:
        top = results[0]
        value = (float(top["lat"]), float(top["lon"]),
                 top.get("display_name", text))
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("geocoding result malformed: %s", exc)
        raise UpstreamError(
            "Geocoding service returned a malformed response.") from exc
    if not in_usa(value[0], value[1]):
        return None
    return value


def _photon_geocode(text):
    """Photon lookup -> (lat, lng, display_name) or None if no US match.

    Raises UpstreamError when Photon is unavailable or malformed.
    """
    _status, payload = get_json(
        f"{settings.PHOTON_BASE_URL}/api/",
        params={"q": text, "limit": 5, "lang": "en"},
        headers={"User-Agent": settings.HTTP_USER_AGENT},
        timeout=15,
        service="Geocoding",
    )
    if not isinstance(payload, dict) or not isinstance(
            payload.get("features"), list):
        logger.warning("photon payload malformed: %r", type(payload))
        raise UpstreamError("Geocoding service returned a malformed response.")
    for feature in payload["features"]:
        try:
            lng, lat = feature["geometry"]["coordinates"][:2]
            lat, lng = float(lat), float(lng)
        except (KeyError, TypeError, ValueError):
            continue  # skip malformed entries, keep the rest
        props = feature.get("properties") or {}
        if (props.get("countrycode") or "").upper() not in ("", "US"):
            continue
        if not in_usa(lat, lng):
            continue
        name = props.get("name") or text
        state = props.get("state") or ""
        display = f"{name}, {state}, USA" if state else f"{name}, USA"
        return lat, lng, display
    return None


def geocode_place(text):
    """Resolve a place name (or 'lat,lng') to (lat, lng, display_name).

    Order: coordinates, cache, Nominatim, strict local-index match,
    Photon. Nominatim stays authoritative on the healthy path so
    coordinates (and downstream route geometry) are unchanged; the
    local index and Photon only answer when Nominatim is down or
    finds nothing. Results are cached; repeat lookups cost no
    external calls. Raises GeocodeError if no US location matches,
    UpstreamError if every geocoding service is unavailable.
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

    nominatim_down = False
    try:
        value = _nominatim_geocode(text)
    except UpstreamError:
        nominatim_down = True
        value = None
        logger.warning("Nominatim unavailable; trying local index/Photon")
    if value is None:
        # Offline exact match next: instant, and it keeps well-known
        # places resolvable even with every geocoder down. It runs
        # after Nominatim so healthy-path coordinates (and therefore
        # route geometry and hero numbers) stay Nominatim's.
        value = local_place_match(text)
    if value is None:
        try:
            value = _photon_geocode(text)
        except UpstreamError:
            if nominatim_down:
                raise
            value = None  # Nominatim was healthy and found nothing
    if value is None:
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


def _photon_suggestions(text):
    """Photon fallback suggestions in the local index's shape."""
    _status, payload = get_json(
        f"{settings.PHOTON_BASE_URL}/api/",
        params={"q": text, "limit": 5, "lang": "en"},
        headers={"User-Agent": settings.HTTP_USER_AGENT},
        timeout=15,
        service="Geocoding",
    )
    if not isinstance(payload, dict) or not isinstance(
            payload.get("features"), list):
        logger.warning("photon suggest payload malformed: %r", type(payload))
        raise UpstreamError("Geocoding service returned a malformed response.")

    suggestions = []
    for feature in payload["features"]:
        try:
            lng, lat = feature["geometry"]["coordinates"][:2]
            lat, lng = round(float(lat), 6), round(float(lng), 6)
        except (KeyError, TypeError, ValueError):
            continue  # skip malformed entries, keep the rest
        props = feature.get("properties") or {}
        if (props.get("countrycode") or "").upper() not in ("", "US"):
            continue
        if not in_usa(lat, lng):
            continue
        name = props.get("name") or text
        state = _STATE_NAME_TO_CODE.get(
            (props.get("state") or "").strip().lower(), "")
        label = f"{name}, {state}" if state else name
        suggestions.append({
            "name": name, "state": state, "label": label,
            "lat": lat, "lng": lng, "type": "place",
        })
    return suggestions


def _upstream_suggestions(text):
    """Nominatim suggestions, falling back to Photon on outage."""
    try:
        return _nominatim_suggestions(text)
    except UpstreamError:
        logger.warning("Nominatim suggest unavailable; trying Photon")
        return _photon_suggestions(text)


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
        for extra in _upstream_suggestions(text):
            marker = (extra["name"].lower(), extra["state"])
            if marker in seen:
                continue
            seen.add(marker)
            suggestions.append(extra)
            if len(suggestions) >= SUGGEST_LIMIT:
                break
    cache.set(key, suggestions, timeout=SUGGEST_CACHE_TIMEOUT_S)
    return suggestions
