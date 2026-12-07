"""Small spherical-geometry helpers (miles everywhere).

The route polyline from OSRM is a list of (lat, lng) vertices. For planning
we need, for every candidate station:

* ``along_miles`` — distance from the route start to the station's closest
  point on the polyline ("mile marker"), and
* ``detour_miles`` — perpendicular distance from the station to the route
  (one-way; the truck drives it twice: off the route and back).

Projection is done segment-by-segment in a local equirectangular plane,
which is accurate to well under 1% for the short segments involved.
"""
import math

EARTH_RADIUS_MILES = 3958.8


def haversine_miles(lat1, lng1, lat2, lng2):
    """Great-circle distance between two points, in miles."""
    p = math.pi / 180.0
    d_lat = (lat2 - lat1) * p
    d_lng = (lng2 - lng1) * p
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin(d_lng / 2) ** 2
    )
    return 2 * EARTH_RADIUS_MILES * math.asin(math.sqrt(a))


def _to_local_xy(lat, lng, ref_lat, ref_lng):
    """Project (lat, lng) to a local plane in miles around a reference point."""
    x = math.radians(lng - ref_lng) * EARTH_RADIUS_MILES * math.cos(math.radians(ref_lat))
    y = math.radians(lat - ref_lat) * EARTH_RADIUS_MILES
    return x, y


def project_onto_segment(lat, lng, a_lat, a_lng, b_lat, b_lng):
    """Project a point onto segment A→B.

    Returns (fraction, perp_miles) where fraction in [0, 1] is the position
    along the segment and perp_miles is the distance to the segment.
    """
    ax, ay = _to_local_xy(a_lat, a_lng, a_lat, a_lng)
    bx, by = _to_local_xy(b_lat, b_lng, a_lat, a_lng)
    px, py = _to_local_xy(lat, lng, a_lat, a_lng)
    dx, dy = bx - ax, by - ay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq == 0:
        return 0.0, math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / seg_len_sq
    t = max(0.0, min(1.0, t))
    cx, cy = ax + t * dx, ay + t * dy
    return t, math.hypot(px - cx, py - cy)


class RoutePolyline:
    """A route polyline with precomputed cumulative distances.

    Vertices are decimated to roughly one point per mile for projection
    math; the full geometry is kept separately for map rendering.
    """

    def __init__(self, coords_latlng, total_miles=None):
        # coords_latlng: [(lat, lng), ...] in travel order.
        self.coords = coords_latlng
        self.cumulative = [0.0]
        for i in range(1, len(coords_latlng)):
            d = haversine_miles(*coords_latlng[i - 1], *coords_latlng[i])
            self.cumulative.append(self.cumulative[-1] + d)
        # Prefer OSRM's own distance (road-accurate) over our summed chords.
        self.total_miles = total_miles if total_miles else self.cumulative[-1]
        self._scale = self.total_miles / self.cumulative[-1] if self.cumulative[-1] else 1.0
        # Per-segment bounding boxes for a cheap reject in project():
        # (min_lat, max_lat, min_lng, max_lng, cos_of_max_abs_lat).
        self._seg_bbox = []
        for i in range(1, len(coords_latlng)):
            a_lat, a_lng = coords_latlng[i - 1]
            b_lat, b_lng = coords_latlng[i]
            max_abs_lat = max(abs(a_lat), abs(b_lat))
            self._seg_bbox.append((
                min(a_lat, b_lat), max(a_lat, b_lat),
                min(a_lng, b_lng), max(a_lng, b_lng),
                math.cos(math.radians(max_abs_lat)),
            ))

    def project(self, lat, lng):
        """Return (along_miles, detour_miles) for a point vs this route.

        along_miles is scaled so the polyline end equals the OSRM distance.
        """
        along, perp, _plat, _plng = self.project_full(lat, lng)
        return along, perp

    def project_full(self, lat, lng):
        """Return (along_miles, detour_miles, proj_lat, proj_lng).

        The projection point is where the station's detour leaves the
        route — the API exposes it so the demo can draw the detour leg.
        """
        best_along, best_perp = 0.0, float("inf")
        best_point = self.coords[0] if self.coords else (lat, lng)
        # Miles per degree of latitude is >= ~68.7 everywhere; using the
        # minimum keeps the degree margins conservative (never rejects a
        # segment that could beat best_perp).
        miles_per_deg_lat = math.radians(1.0) * EARTH_RADIUS_MILES  # ~69.09
        cos_point = math.cos(math.radians(abs(lat)))
        n_seg = len(self.coords) - 1

        # Seed pass: fully evaluate every 16th segment so the main scan
        # starts with a tight best_perp and the bbox reject below can
        # skip almost everything. Only the distance is seeded; the main
        # scan still resolves ties to the earliest segment, exactly as
        # an unseeded scan would.
        if n_seg > 32:
            for i in range(1, n_seg + 1, 16):
                a_lat, a_lng = self.coords[i - 1]
                b_lat, b_lng = self.coords[i]
                _t, perp = project_onto_segment(lat, lng, a_lat, a_lng,
                                                b_lat, b_lng)
                if perp < best_perp:
                    best_perp = perp

        found = False
        for i in range(1, n_seg + 1):
            if best_perp != float("inf"):
                min_lat, max_lat, min_lng, max_lng, cos_seg = self._seg_bbox[i - 1]
                lat_margin = best_perp / 68.7
                if lat < min_lat - lat_margin or lat > max_lat + lat_margin:
                    continue
                lng_margin = best_perp / (miles_per_deg_lat * min(cos_point, cos_seg))
                if lng < min_lng - lng_margin or lng > max_lng + lng_margin:
                    continue
            a_lat, a_lng = self.coords[i - 1]
            b_lat, b_lng = self.coords[i]
            t, perp = project_onto_segment(lat, lng, a_lat, a_lng, b_lat, b_lng)
            if perp < best_perp or (perp == best_perp and not found):
                seg_len = self.cumulative[i] - self.cumulative[i - 1]
                best_along = (self.cumulative[i - 1] + t * seg_len) * self._scale
                best_perp = perp
                best_point = (a_lat + t * (b_lat - a_lat),
                              a_lng + t * (b_lng - a_lng))
                found = True
        return best_along, best_perp, best_point[0], best_point[1]


def decimate(coords_latlng, min_spacing_miles=1.0):
    """Thin a polyline to ~1 point per mile (keeps first/last)."""
    if len(coords_latlng) <= 2:
        return coords_latlng
    out = [coords_latlng[0]]
    for pt in coords_latlng[1:-1]:
        if haversine_miles(*out[-1], *pt) >= min_spacing_miles:
            out.append(pt)
    out.append(coords_latlng[-1])
    return out


def simplify_coords(coords_latlng, tolerance_deg=0.0004):
    """Douglas-Peucker simplification of a (lat, lng) polyline.

    ``tolerance_deg`` is in degrees (~0.0004° ≈ 45 m): points whose
    perpendicular deviation from the simplified line stays within the
    tolerance are dropped. Used for the API's ``geometry=simplified``
    responses, which shrink a ~1 MB GeoJSON route to a few tens of KB
    with no visible change at map zoom levels.
    """
    n = len(coords_latlng)
    if n <= 2:
        return list(coords_latlng)
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        lo, hi = stack.pop()
        if hi <= lo + 1:
            continue
        a_lat, a_lng = coords_latlng[lo]
        b_lat, b_lng = coords_latlng[hi]
        dx, dy = b_lng - a_lng, b_lat - a_lat
        seg_len = math.hypot(dx, dy)
        worst_i, worst_d = -1, tolerance_deg
        for i in range(lo + 1, hi):
            p_lat, p_lng = coords_latlng[i]
            if seg_len == 0:
                d = math.hypot(p_lng - a_lng, p_lat - a_lat)
            else:
                d = abs((p_lng - a_lng) * dy - (p_lat - a_lat) * dx) / seg_len
            if d > worst_d:
                worst_i, worst_d = i, d
        if worst_i > 0:
            keep[worst_i] = True
            stack.append((lo, worst_i))
            stack.append((worst_i, hi))
    return [coords_latlng[i] for i in range(n) if keep[i]]
