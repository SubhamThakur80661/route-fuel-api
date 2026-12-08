"""Local US place index for autocomplete ranking.

Nominatim's /search is not a prefix autocomplete ranker: for "chic"
it returns places literally named "Chic" before Chicago. This index
ranks the way a maps product does — prefix matches first, then
population — over two offline sources:

* ``data/us_cities.json``: major US cities with population.
* Station cities from the catalogue (city/state + mean coordinates),
  weighted by station count, so truck-stop towns are findable too.

Ranking tiers: exact name prefix, word prefix, substring, then
fuzzy (edit distance <= 2). Within a tier, higher weight wins.
Nominatim remains a fallback in ``geocoding.suggest_places`` when
the local index has fewer than 3 hits.
"""
import json
import re
import threading

from django.conf import settings

_lock = threading.Lock()
_index = None
_index_fingerprint = None

_NON_ALNUM = re.compile(r"[^a-z0-9 ]+")


def _normalize(text):
    return _NON_ALNUM.sub(" ", (text or "").lower()).strip()


def _levenshtein(a, b, limit=2):
    """Edit distance with early exit above ``limit`` (returns limit+1)."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        row_min = i
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (0 if ca == cb else 1)))
            row_min = min(row_min, cur[j])
        if row_min > limit:
            return limit + 1
        prev = cur
    return prev[-1]


def _load_cities():
    path = settings.DATA_DIR / "us_cities.json"
    try:
        rows = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    places = []
    for row in rows:
        places.append({
            "name": row["name"], "state": row["state"],
            "lat": float(row["lat"]), "lng": float(row["lng"]),
            "weight": float(row.get("population") or 0),
            "type": "city",
        })
    return places


def _station_cities():
    """Catalogue cities with mean coordinates, weighted by station count."""
    from django.db.models import Avg, Count

    from ..models import Station

    rows = (
        Station.objects.filter(latitude__isnull=False,
                               longitude__isnull=False)
        .values("city", "state")
        .annotate(lat=Avg("latitude"), lng=Avg("longitude"),
                  n=Count("id"))
    )
    places = []
    for row in rows:
        name = (row["city"] or "").strip()
        if not name:
            continue
        places.append({
            "name": name.title() if name.isupper() else name,
            "state": row["state"],
            "lat": round(float(row["lat"]), 6),
            "lng": round(float(row["lng"]), 6),
            # Pseudo-population: a town with 20 truck stops should
            # outrank a hamlet, but never a real metro.
            "weight": float(row["n"]) * 4000.0,
            "type": "station_city",
        })
    return places


def _fingerprint():
    # Same content-sensitive fingerprint as the station grid index.
    from .stations import _fingerprint as station_fingerprint

    return station_fingerprint()


def _get_index():
    global _index, _index_fingerprint
    fingerprint = _fingerprint()
    if _index is not None and fingerprint == _index_fingerprint:
        return _index
    merged = {}
    for place in _load_cities() + _station_cities():
        key = (_normalize(place["name"]), place["state"])
        existing = merged.get(key)
        if existing is None or place["weight"] > existing["weight"]:
            merged[key] = place
    index = []
    for place in merged.values():
        norm = _normalize(place["name"])
        index.append({**place, "_norm": norm, "_words": norm.split()})
    with _lock:
        if _index is None or fingerprint != _index_fingerprint:
            _index, _index_fingerprint = index, fingerprint
        return _index


def _tier(place, query):
    norm = place["_norm"]
    if norm.startswith(query):
        return 0
    if any(word.startswith(query) for word in place["_words"]):
        return 1
    if query in norm:
        return 2
    # Fuzzy: compare against the full name and its first word.
    if _levenshtein(norm, query) <= 2 or (
            place["_words"] and _levenshtein(place["_words"][0], query) <= 2):
        return 3
    return None


def nearest_places(lat, lng, limit=3):
    """Local-index places nearest to (lat, lng), closest first.

    Used to pick on-road waypoints when a long route must be split
    into provider-sized segments: a catalogue city is guaranteed to
    sit on the road network, unlike a raw interpolated point.
    """
    from .geometry import haversine_miles

    scored = sorted(
        _get_index(),
        key=lambda p: haversine_miles(lat, lng, p["lat"], p["lng"]))
    return [{
        "name": p["name"], "state": p["state"],
        "label": f"{p['name']}, {p['state']}",
        "lat": round(p["lat"], 6), "lng": round(p["lng"], 6),
        "type": p["type"],
    } for p in scored[:limit]]


def exact_place(name, state_code=None):
    """Unique exact-name local place, or None.

    Strict counterpart to search_places for geocoding: the normalised
    name must match exactly. With ``state_code`` the state must match
    too; without it, a name shared by several states (Springfield)
    returns None so the caller falls through to a real geocoder.
    """
    q = _normalize(name)
    if not q:
        return None
    matches = [p for p in _get_index() if p["_norm"] == q]
    if state_code:
        matches = [p for p in matches if p["state"] == state_code]
    if len(matches) != 1:
        return None
    place = matches[0]
    return {
        "name": place["name"],
        "state": place["state"],
        "label": f"{place['name']}, {place['state']}",
        "lat": round(place["lat"], 6),
        "lng": round(place["lng"], 6),
        "type": place["type"],
    }


def search_places(query, limit=5):
    """Ranked local suggestions for ``query`` (possibly empty list)."""
    q = _normalize(query)
    if not q:
        return []
    scored = []
    for place in _get_index():
        tier = _tier(place, q)
        if tier is None:
            continue
        scored.append((tier, -place["weight"], place["name"], place))
    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    results = []
    for _tier_no, _neg_weight, _name, place in scored[:limit]:
        results.append({
            "name": place["name"],
            "state": place["state"],
            "label": f"{place['name']}, {place['state']}",
            "lat": round(place["lat"], 6),
            "lng": round(place["lng"], 6),
            "type": place["type"],
        })
    return results
