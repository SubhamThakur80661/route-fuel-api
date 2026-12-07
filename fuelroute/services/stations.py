"""In-memory spatial index over the station catalogue.

Stations are bucketed into a 0.5° x 0.5° grid (~35 miles). For a route we
only project stations from buckets the route passes near, instead of all
~6.7k stations. The index is built lazily on first use and rebuilt if the
station table changes (checked via row count + max id).
"""
import math
import threading

from ..models import Station
from .geometry import haversine_miles
from .optimizer import Candidate

_CELL = 0.5  # degrees
_lock = threading.Lock()
_index = None
_index_fingerprint = None


def _cell_key(lat, lng):
    return (math.floor(lat / _CELL), math.floor(lng / _CELL))


def _build_index():
    global _index, _index_fingerprint
    qs = Station.objects.filter(latitude__isnull=False, longitude__isnull=False)
    fingerprint = (qs.count(), qs.order_by("-id").values_list("id", flat=True).first())
    if _index is not None and fingerprint == _index_fingerprint:
        return _index
    grid = {}
    for st in qs.iterator():
        grid.setdefault(_cell_key(st.latitude, st.longitude), []).append(st)
    _index, _index_fingerprint = grid, fingerprint
    return grid


def stations_near_route(polyline, corridor_miles):
    """Return Candidate list: stations within corridor of the route.

    Each candidate carries its route mile marker and round-trip detour
    (2 x perpendicular distance). The corridor filter applies to the
    one-way perpendicular distance.
    """
    with _lock:
        grid = _build_index()

    # Collect stations from grid cells touched by the route (with a
    # one-cell safety margin, which covers any corridor up to ~35 miles).
    seen_ids = set()
    nearby = []
    for lat, lng in polyline.coords:
        cx, cy = _cell_key(lat, lng)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for st in grid.get((cx + dx, cy + dy), []):
                    if st.id not in seen_ids:
                        seen_ids.add(st.id)
                        nearby.append(st)

    candidates = []
    for st in nearby:
        along, perp = polyline.project(st.latitude, st.longitude)
        if perp <= corridor_miles:
            candidates.append(
                Candidate(
                    station_id=st.opis_id,
                    name=st.name,
                    city=st.city,
                    state=st.state,
                    price=float(st.price),
                    mile=along,
                    detour_miles=2.0 * perp,
                    latitude=st.latitude,
                    longitude=st.longitude,
                )
            )
    candidates.sort(key=lambda c: c.mile)
    return candidates
