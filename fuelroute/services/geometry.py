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

    def project(self, lat, lng):
        """Return (along_miles, detour_miles) for a point vs this route.

        along_miles is scaled so the polyline end equals the OSRM distance.
        """
        best_along, best_perp = 0.0, float("inf")
        for i in range(1, len(self.coords)):
            a_lat, a_lng = self.coords[i - 1]
            b_lat, b_lng = self.coords[i]
            # Cheap reject: skip segments whose endpoints are both far away.
            if (
                haversine_miles(lat, lng, a_lat, a_lng) > best_perp + 60
                and haversine_miles(lat, lng, b_lat, b_lng) > best_perp + 60
            ):
                continue
            t, perp = project_onto_segment(lat, lng, a_lat, a_lng, b_lat, b_lng)
            if perp < best_perp:
                seg_len = self.cumulative[i] - self.cumulative[i - 1]
                best_along = (self.cumulative[i - 1] + t * seg_len) * self._scale
                best_perp = perp
        return best_along, best_perp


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
