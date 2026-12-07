"""Coarse USA boundary polygons for coordinate validation.

The assignment scope is routes within the USA. A loose bounding box
accepts Toronto, Mexico City and Vancouver, so raw coordinates (and
geocoded results) are validated with a point-in-polygon test against
simplified boundary polygons bundled here.

The polygons are intentionally coarse (tens of points): the accuracy
goal is that every US metro is inside and the obvious non-US cities
near the border (Toronto, Vancouver, Mexico City, London) are
outside. Border towns within a few miles of the line may be
misclassified either way; place-name geocoding still uses
Nominatim's ``countrycodes=us`` filter as the primary check.

``in_conus`` covers the contiguous USA (mainland + Florida Keys),
which is the road network this planner can actually route over;
Alaska/Hawaii/Puerto Rico coordinates pass ``in_usa`` but are
reported as outside the planner's coverage (HTTP 422).
"""

# Mainland outline as (lng, lat) pairs, clockwise from Maine.
_MAINLAND = [
    (-66.95, 44.80), (-68.80, 47.10), (-69.23, 47.46), (-71.08, 45.30),
    (-71.50, 45.00), (-73.34, 45.00), (-74.90, 45.00), (-75.00, 44.55),
    (-76.80, 43.62), (-77.60, 43.32), (-78.95, 43.05), (-80.52, 42.27),
    (-81.69, 41.50), (-83.20, 42.45), (-82.45, 43.00), (-82.42, 43.98),
    (-84.63, 46.52), (-84.80, 46.90), (-88.00, 46.90), (-89.60, 46.90),
    (-92.00, 46.80), (-92.30, 47.00), (-92.60, 48.25), (-93.60, 48.72),
    (-94.80, 48.75), (-95.15, 49.35), (-97.23, 49.00), (-104.00, 49.00),
    (-110.00, 49.00), (-116.05, 49.00), (-122.75, 49.00), (-122.75, 48.38),
    (-124.73, 48.38), (-124.10, 47.92), (-124.05, 46.28), (-123.94, 45.94),
    (-124.02, 44.60), (-124.22, 43.30), (-124.41, 42.00), (-124.22, 40.44),
    (-123.80, 39.30), (-122.52, 37.70), (-121.90, 36.62), (-120.90, 34.60),
    (-118.42, 33.75), (-117.25, 32.55), (-117.00, 32.54), (-114.81, 32.53),
    (-114.63, 32.20), (-111.05, 31.25), (-108.21, 31.78), (-106.40, 31.68),
    (-104.90, 29.32), (-103.10, 28.98), (-102.90, 29.30), (-100.50, 29.30),
    (-99.55, 27.45), (-97.55, 25.85), (-97.15, 26.10), (-97.40, 27.80),
    (-95.30, 28.95), (-93.80, 29.70), (-91.50, 29.40), (-89.60, 29.20),
    (-89.00, 30.40), (-87.40, 30.40), (-85.40, 29.70), (-82.80, 28.00),
    (-82.00, 26.90), (-81.15, 25.20), (-80.45, 25.10), (-80.10, 25.85),
    (-80.03, 26.80),
    (-80.60, 28.60), (-81.30, 30.40), (-81.00, 32.00), (-79.90, 32.80),
    (-78.70, 33.90), (-76.70, 35.20), (-75.90, 37.00), (-75.10, 38.45),
    (-74.00, 39.40), (-73.95, 40.60), (-72.00, 41.20), (-70.80, 41.70),
    (-70.20, 42.10), (-70.80, 42.90), (-68.80, 44.30),
]

_FLORIDA_KEYS = [
    (-82.05, 24.95), (-81.00, 25.05), (-80.40, 25.25), (-80.90, 24.55),
    (-81.80, 24.40), (-82.10, 24.65),
]

_ALASKA = [
    (-168.00, 65.80), (-165.00, 60.50), (-162.00, 58.50), (-158.00, 56.50),
    (-152.00, 58.50), (-147.00, 60.50), (-141.00, 60.00), (-136.00, 57.50),
    (-131.00, 55.50), (-130.00, 54.50), (-132.50, 57.50), (-135.50, 59.00),
    (-139.00, 59.50), (-141.00, 60.30), (-141.00, 64.00), (-141.00, 69.50),
    (-148.00, 70.30), (-156.00, 71.30), (-161.00, 70.50), (-165.00, 68.50),
]

_HAWAII = [
    (-161.00, 22.30), (-159.80, 22.20), (-157.00, 21.70), (-155.00, 20.30),
    (-154.80, 19.00), (-155.80, 18.90), (-157.00, 20.80), (-158.30, 21.30),
    (-160.20, 21.90),
]

_PUERTO_RICO = [
    (-67.30, 18.50), (-65.60, 18.50), (-65.60, 17.90), (-67.30, 17.90),
]

_USA_POLYGONS = [_MAINLAND, _FLORIDA_KEYS, _ALASKA, _HAWAII, _PUERTO_RICO]
_CONUS_POLYGONS = [_MAINLAND, _FLORIDA_KEYS]


def _point_in_polygon(lat, lng, polygon):
    """Ray-casting point-in-polygon test (polygon vertices are (lng, lat))."""
    inside = False
    n = len(polygon)
    j = n - 1
    for i in range(n):
        xi, yi = polygon[i]
        xj, yj = polygon[j]
        if (yi > lat) != (yj > lat):
            x_at_lat = xi + (lat - yi) * (xj - xi) / (yj - yi)
            if lng < x_at_lat:
                inside = not inside
        j = i
    return inside


def in_usa(lat, lng):
    """True when (lat, lng) is inside the coarse USA boundary."""
    return any(_point_in_polygon(lat, lng, poly) for poly in _USA_POLYGONS)


def in_conus(lat, lng):
    """True when (lat, lng) is in the contiguous USA (lower 48 + Keys)."""
    return any(_point_in_polygon(lat, lng, poly) for poly in _CONUS_POLYGONS)
