"""In-memory spatial index over the station catalogue.

Stations are bucketed into a 0.5° x 0.5° grid (~35 miles). For a route we
only project stations from buckets the route passes near, instead of all
~6.7k stations. The index is built lazily on first use and rebuilt if the
station table changes (checked via row count + max id).
"""
import math
import threading

from ..models import Station
from .optimizer import Candidate

_CELL = 0.5  # degrees
_MILES_PER_DEG = math.radians(1.0) * 3958.8  # ~69.09
_lock = threading.Lock()
_index = None
_index_fingerprint = None
_mean_price = None
_mean_price_fingerprint = None


def _cell_key(lat, lng):
    return (math.floor(lat / _CELL), math.floor(lng / _CELL))


def _fingerprint():
    """Cheap catalogue fingerprint: any reload changes it.

    Count + id aggregates alone can collide when a catalogue is
    replaced by a different set of the same size; coordinate sums
    make the fingerprint content-sensitive.
    """
    from django.db.models import Count, Max, Sum

    agg = Station.objects.filter(
        latitude__isnull=False, longitude__isnull=False).aggregate(
        n=Count("id"), max_id=Max("id"), sum_id=Sum("id"),
        sum_lat=Sum("latitude"), sum_lng=Sum("longitude"))
    return (agg["n"], agg["max_id"], agg["sum_id"],
            round(agg["sum_lat"] or 0.0, 6), round(agg["sum_lng"] or 0.0, 6))


def _build_grid():
    grid = {}
    qs = Station.objects.filter(latitude__isnull=False, longitude__isnull=False)
    for st in qs.iterator():
        grid.setdefault(_cell_key(st.latitude, st.longitude), []).append(st)
    return grid


def _get_index():
    """Return the station grid, rebuilding outside the lock if stale."""
    global _index, _index_fingerprint
    fingerprint = _fingerprint()
    if _index is not None and fingerprint == _index_fingerprint:
        return _index
    grid = _build_grid()  # expensive part runs without holding the lock
    with _lock:
        # Double-checked: another thread may have swapped in a fresh index.
        if _index is None or fingerprint != _index_fingerprint:
            _index, _index_fingerprint = grid, fingerprint
        return _index


def catalogue_mean_price():
    """Mean price across all routable stations (USD/gallon).

    Used to value fuel burned on trips with no en-route purchases.
    Cached against the same fingerprint as the spatial index, so a
    catalogue reload invalidates it.
    """
    global _mean_price, _mean_price_fingerprint
    fingerprint = _fingerprint()
    if _mean_price is not None and fingerprint == _mean_price_fingerprint:
        return _mean_price
    from django.db.models import Avg

    mean = Station.objects.filter(
        latitude__isnull=False, longitude__isnull=False
    ).aggregate(mean=Avg("price"))["mean"]
    mean = float(mean) if mean is not None else 0.0
    with _lock:
        if _mean_price is None or fingerprint != _mean_price_fingerprint:
            _mean_price, _mean_price_fingerprint = mean, fingerprint
        return _mean_price


def stations_near_route(polyline, corridor_miles):
    """Return Candidate list: stations within corridor of the route.

    Each candidate carries its route mile marker and round-trip detour
    (2 x perpendicular distance). The corridor filter applies to the
    one-way perpendicular distance.
    """
    grid = _get_index()

    # Collect stations from grid cells touched by the route, with a
    # safety margin sized from the corridor width: a station within the
    # corridor can sit up to ceil(corridor / cell_miles) cells away from
    # the nearest route vertex's cell (cell_miles uses the narrower
    # longitude cell width at the route's highest latitude).
    max_abs_lat = max(abs(lat) for lat, _lng in polyline.coords)
    cell_miles = _CELL * _MILES_PER_DEG * math.cos(math.radians(max_abs_lat))
    margin = int(math.ceil(corridor_miles / cell_miles)) + 1
    seen_ids = set()
    nearby = []
    for lat, lng in polyline.coords:
        cx, cy = _cell_key(lat, lng)
        for dx in range(-margin, margin + 1):
            for dy in range(-margin, margin + 1):
                for st in grid.get((cx + dx, cy + dy), []):
                    if st.id not in seen_ids:
                        seen_ids.add(st.id)
                        nearby.append(st)

    candidates = []
    for st in nearby:
        along, perp, proj_lat, proj_lng = polyline.project_full(
            st.latitude, st.longitude)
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
                    coordinate_precision=st.geocode_precision,
                    address=st.address or "",
                    price_observations=st.price_observations or 1,
                    price_min=float(st.price_min) if st.price_min is not None
                    else float(st.price),
                    price_max=float(st.price_max) if st.price_max is not None
                    else float(st.price),
                    route_latitude=proj_lat,
                    route_longitude=proj_lng,
                )
            )
    candidates.sort(key=lambda c: c.mile)
    return candidates
