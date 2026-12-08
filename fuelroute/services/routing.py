"""Driving routes via OSRM, with Valhalla as fallback (OSM data).

One routing lookup per uncached request. OSRM is tried first (one
call asking for up to three alternatives, ``alternatives=3``); if
OSRM is unavailable (429/5xx/timeout after its retry, malformed
payload) or reports no route, the same lookup falls back to the
public Valhalla instance (``alternates: 2``). The public OSRM demo
server rejects some cloud egress IPs, so the fallback keeps the API
up when OSRM will not answer from the deployment's network. Both
providers' responses are mapped into the same internal route tuple
and cached by rounded coordinates, so repeat requests make zero
external calls. Public-instance fair use: reasonable request volume,
no bulk use.
"""
import hashlib
import logging
import re
import threading

from django.conf import settings
from django.core.cache import cache

from .geometry import RoutePolyline, decimate
from .upstream import UpstreamError, get_json, post_json

logger = logging.getLogger(__name__)

METERS_PER_MILE = 1609.344


class RoutingError(Exception):
    """Raised when no provider can produce a route (HTTP 422)."""


# Actual upstream HTTP attempts made by the most recent get_routes
# call on this thread (retries and fallback calls included). The
# planner reads it for meta.external_calls; routing runs on the
# request thread, so a thread-local is exact.
_tls = threading.local()


def reset_route_call_count():
    _tls.calls = 0


def route_call_count():
    return getattr(_tls, "calls", 0)


def _count_attempt():
    _tls.calls = getattr(_tls, "calls", 0) + 1


def route_cache_key(start_latlng, finish_latlng):
    """Cache key for a route lookup (planner uses it to count calls)."""
    (s_lat, s_lng), (f_lat, f_lng) = start_latlng, finish_latlng
    raw = f"{s_lat:.4f},{s_lng:.4f}->{f_lat:.4f},{f_lng:.4f}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"osrm3:{digest[:32]}"


MAX_STEPS = 40


def _road_label(step):
    """Human road label from an OSRM step: prefer the route ref
    (e.g. "I 35 N" -> "I-35 N"), else the road name."""
    ref = (step.get("ref") or "").strip()
    name = (step.get("name") or "").strip()
    if ref:
        ref = ref.split(";")[0].strip()
        if ref.startswith("I "):
            ref = "I-" + ref[2:]
        return ref
    return name


def _instruction(step):
    """Build a Google-style instruction from an OSRM step maneuver."""
    man = step.get("maneuver") or {}
    mtype = (man.get("type") or "").lower()
    modifier = (man.get("modifier") or "").lower()
    road = _road_label(step)
    exits = (step.get("exits") or "").strip()
    destinations = (step.get("destinations") or "").strip()
    destinations = re.sub(r"\bI (\d)", r"I-\1", destinations)
    onto = f" onto {road}" if road else ""
    on = f" on {road}" if road else ""
    if mtype == "depart":
        compass = {"north", "northeast", "east", "southeast",
                   "south", "southwest", "west", "northwest"}
        direction = modifier if modifier in compass else ""
        if not direction:
            bearing = man.get("bearing_after")
            if bearing is not None:
                dirs = ["north", "northeast", "east", "southeast",
                        "south", "southwest", "west", "northwest"]
                direction = dirs[int((bearing % 360) / 45 + 0.5) % 8]
        direction = direction or "out"
        return f"Head {direction}{on}" if road else f"Head {direction}"
    if mtype == "arrive":
        return "Arrive at your destination"
    if mtype == "turn" or mtype == "end of road":
        if modifier in ("straight", ""):
            return f"Continue straight{onto}" if road else "Continue straight"
        if modifier == "uturn":
            return f"Make a U-turn{onto}"
        return f"Turn {modifier}{onto}"
    if mtype == "new name":
        return f"Continue{onto}" if road else "Continue"
    if mtype == "continue":
        if modifier and modifier != "straight":
            return f"Keep {modifier}{on}"
        return f"Continue{on}" if road else "Continue straight"
    if mtype == "merge":
        return f"Merge{onto}" if road else "Merge"
    if mtype == "on ramp":
        base = f"Take exit {exits}" if exits else "Take the ramp"
        return base + onto
    if mtype == "off ramp":
        base = f"Take exit {exits}" if exits else "Take the exit"
        if destinations:
            return f"{base} toward {destinations}"
        return base + onto
    if mtype == "fork":
        keep = modifier or "straight"
        return f"Keep {keep} at the fork{onto}"
    if mtype in ("roundabout", "rotary", "roundabout turn"):
        exit_no = man.get("exit")
        base = f"At the roundabout, take exit {exit_no}" if exit_no else "At the roundabout"
        return base + onto
    if mtype == "exit roundabout" or mtype == "exit rotary":
        return f"Exit the roundabout{onto}"
    return f"Continue{on}" if road else "Continue"


def _merge_steps(raw):
    """Merge/fold/cap raw display steps (shared by both providers)."""
    if not raw:
        return []
    # Merge consecutive steps on the same road when the later one is a
    # plain continuation (continue / new name / straight turn).
    merged = [raw[0]]
    for step in raw[1:]:
        prev = merged[-1]
        same_road = step["road_name"] and step["road_name"] == prev["road_name"]
        continuation = step["maneuver_type"] in (
            "continue", "new name") or (
            step["maneuver_type"] == "turn" and step["modifier"] in ("straight", ""))
        if same_road and continuation:
            prev["distance_miles"] = round(
                prev["distance_miles"] + step["distance_miles"], 2)
        else:
            merged.append(step)
    # Fold sub-0.05-mile steps (except depart/arrive) into the previous.
    folded = []
    for step in merged:
        if (folded and step["distance_miles"] < 0.05
                and step["maneuver_type"] not in ("depart", "arrive")):
            folded[-1]["distance_miles"] = round(
                folded[-1]["distance_miles"] + step["distance_miles"], 2)
        else:
            folded.append(step)
    # Cap: repeatedly fold the shortest middle step into its predecessor.
    while len(folded) > MAX_STEPS:
        idx = min(range(1, len(folded) - 1),
                  key=lambda i: folded[i]["distance_miles"])
        folded[idx - 1]["distance_miles"] = round(
            folded[idx - 1]["distance_miles"] + folded[idx]["distance_miles"], 2)
        del folded[idx]
    return folded


def _parse_steps(route):
    """Flatten OSRM legs[].steps[] into display steps."""
    raw = []
    for leg in route.get("legs") or []:
        for step in leg.get("steps") or []:
            man = step.get("maneuver") or {}
            loc = man.get("location") or [None, None]
            raw.append({
                "instruction": _instruction(step),
                "road_name": _road_label(step),
                "distance_miles": round(
                    (step.get("distance") or 0) / METERS_PER_MILE, 2),
                "maneuver_type": (man.get("type") or "").lower(),
                "modifier": (man.get("modifier") or "").lower(),
                "latitude": loc[1],
                "longitude": loc[0],
            })
    return _merge_steps(raw)


def _parse_route(route):
    """One OSRM route object -> (polyline, geojson, miles, seconds, steps)."""
    try:
        distance_miles = route["distance"] / METERS_PER_MILE
        duration_s = route["duration"]
        # GeoJSON coordinates are [lng, lat]; our geometry helpers use (lat, lng).
        coords = [(lat, lng) for lng, lat in route["geometry"]["coordinates"]]
        if len(coords) < 2:
            raise ValueError("route geometry has fewer than 2 points")
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("routing result malformed: %s", exc)
        raise UpstreamError(
            "Routing service returned a malformed response.") from exc

    polyline = RoutePolyline(decimate(coords, 1.0), total_miles=distance_miles)
    geojson = route["geometry"]  # full-resolution LineString for map rendering
    try:
        steps = _parse_steps(route)
    except Exception:  # directions are best-effort; never fail the plan
        logger.warning("could not parse route steps", exc_info=True)
        steps = []
    return polyline, geojson, distance_miles, duration_s, steps


def _osrm_routes(start_latlng, finish_latlng):
    """Route options from one OSRM call (alternatives=3)."""
    (s_lat, s_lng), (f_lat, f_lng) = start_latlng, finish_latlng
    url = (
        f"{settings.OSRM_BASE_URL}/route/v1/driving/"
        f"{s_lng},{s_lat};{f_lng},{f_lat}"
    )
    _status, payload = get_json(
        url,
        params={"overview": "full", "geometries": "geojson",
                "steps": "true", "alternatives": 3},
        headers={"User-Agent": settings.HTTP_USER_AGENT},
        timeout=30,
        service="Routing",
        on_attempt=_count_attempt,
    )

    if not isinstance(payload, dict):
        logger.warning("routing payload is not an object: %r", type(payload))
        raise UpstreamError("Routing service returned a malformed response.")
    if payload.get("code") != "Ok" or not payload.get("routes"):
        raise RoutingError("No driving route found between the two locations.")
    return [_parse_route(raw) for raw in payload["routes"][:3]]


# --- Valhalla fallback -------------------------------------------------------
# Valhalla maneuver type codes -> our (maneuver_type, modifier) vocabulary
# (the same strings OSRM steps carry, so the demo's icons/labels work).
_VALHALLA_MANEUVER = {
    1: ("depart", ""), 2: ("depart", "right"), 3: ("depart", "left"),
    4: ("arrive", ""), 5: ("arrive", "right"), 6: ("arrive", "left"),
    7: ("new name", ""), 8: ("continue", "straight"),
    9: ("turn", "slight right"), 10: ("turn", "right"),
    11: ("turn", "sharp right"), 12: ("turn", "uturn"),
    13: ("turn", "uturn"), 14: ("turn", "sharp left"),
    15: ("turn", "left"), 16: ("turn", "slight left"),
    17: ("on ramp", "straight"), 18: ("on ramp", "right"),
    19: ("on ramp", "left"), 20: ("off ramp", "right"),
    21: ("off ramp", "left"), 22: ("fork", "straight"),
    23: ("fork", "right"), 24: ("fork", "left"),
    25: ("merge", ""), 26: ("roundabout", ""),
    27: ("exit roundabout", ""), 28: ("continue", "straight"),
    29: ("continue", "straight"),
}


def _decode_polyline6(shape):
    """Decode a Valhalla encoded polyline (precision 6) to (lat, lng)."""
    coords = []
    lat = lng = 0
    index = 0
    while index < len(shape):
        for is_lng in (False, True):
            shift = result = 0
            while True:
                if index >= len(shape):
                    raise ValueError("truncated polyline")
                byte = ord(shape[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else (result >> 1)
            if is_lng:
                lng += delta
            else:
                lat += delta
        coords.append((lat / 1e6, lng / 1e6))
    return coords


def _valhalla_road_name(maneuver):
    """First street name, interstate refs normalised ("I 44" -> "I-44")."""
    names = maneuver.get("street_names") or []
    if not names:
        return ""
    return re.sub(r"\bI (\d)", r"I-\1", str(names[0]).strip())


def _valhalla_steps(leg, coords):
    """Map Valhalla maneuvers to display steps (miles: units=miles)."""
    raw = []
    for man in leg.get("maneuvers") or []:
        mtype, modifier = _VALHALLA_MANEUVER.get(
            man.get("type"), ("continue", "straight"))
        instruction = re.sub(r"\bI (\d)", r"I-\1",
                             (man.get("instruction") or "").strip())
        if instruction.endswith("."):
            instruction = instruction[:-1]
        if mtype == "arrive":
            instruction = "Arrive at your destination"
        elif not instruction:
            instruction = "Continue"
        begin = man.get("begin_shape_index") or 0
        begin = max(0, min(begin, len(coords) - 1)) if coords else 0
        lat, lng = coords[begin] if coords else (None, None)
        raw.append({
            "instruction": instruction,
            "road_name": _valhalla_road_name(man),
            "distance_miles": round(float(man.get("length") or 0), 2),
            "maneuver_type": mtype,
            "modifier": modifier,
            "latitude": lat,
            "longitude": lng,
        })
    return _merge_steps(raw)


def _parse_valhalla_trip(trip):
    """One Valhalla trip -> (polyline, geojson, miles, seconds, steps)."""
    try:
        legs = trip["legs"]
        summary = trip["summary"]
        distance_miles = float(summary["length"])  # units=miles requested
        duration_s = float(summary["time"])
        coords = []
        for leg in legs:
            leg_coords = _decode_polyline6(leg["shape"])
            # Adjacent legs share the joint point; keep it once.
            coords.extend(leg_coords[1:] if coords else leg_coords)
        if len(coords) < 2:
            raise ValueError("route geometry has fewer than 2 points")
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("valhalla result malformed: %s", exc)
        raise UpstreamError(
            "Routing service returned a malformed response.") from exc

    polyline = RoutePolyline(decimate(coords, 1.0), total_miles=distance_miles)
    geojson = {
        "type": "LineString",
        "coordinates": [[lng, lat] for lat, lng in coords],
    }
    try:
        # Maneuver shape indices are leg-local, so steps are built
        # per leg against that leg's own decoded shape.
        steps = []
        for leg in legs:
            steps.extend(_valhalla_steps(leg, _decode_polyline6(leg["shape"])))
        steps = _merge_steps(steps)
    except Exception:  # directions are best-effort; never fail the plan
        logger.warning("could not parse valhalla steps", exc_info=True)
        steps = []
    return polyline, geojson, distance_miles, duration_s, steps


def _valhalla_call(start_latlng, finish_latlng, alternates):
    """One Valhalla /route POST -> list of trip dicts (main + alternates)."""
    (s_lat, s_lng), (f_lat, f_lng) = start_latlng, finish_latlng
    status, payload = post_json(
        f"{settings.VALHALLA_BASE_URL}/route",
        payload={
            "locations": [{"lat": s_lat, "lon": s_lng},
                          {"lat": f_lat, "lon": f_lng}],
            "costing": "auto",
            "alternates": alternates,
            "directions_options": {"units": "miles"},
        },
        headers={"User-Agent": settings.HTTP_USER_AGENT},
        timeout=30,
        service="Routing",
        on_attempt=_count_attempt,
    )
    if not isinstance(payload, dict):
        logger.warning("valhalla payload is not an object: %r", type(payload))
        raise UpstreamError("Routing service returned a malformed response.")
    if status == 400 or "trip" not in payload:
        # Valhalla answers 400 with an error object when no path exists
        # (or the straight-line distance exceeds its 1500 km cap).
        raise RoutingError("No driving route found between the two locations.")
    trips = [payload["trip"]]
    for alternate in (payload.get("alternates") or [])[:alternates]:
        if isinstance(alternate, dict) and isinstance(
                alternate.get("trip"), dict):
            trips.append(alternate["trip"])
    return trips


# The public Valhalla instance rejects routes whose straight-line
# origin-destination distance exceeds 1500 km (~932 mi). Longer trips
# are split into segments joined at catalogue cities (on-road
# waypoints), one Valhalla call per segment, legs stitched together.
# The 880-mile threshold keeps a margin under the cap while leaving
# ordinary long hauls (Dallas-Chicago is 805 mi) on the single-call
# path with alternates.
_VALHALLA_MAX_SEGMENT_MILES = 880.0
_VALHALLA_WAYPOINT_TRIES = 3


def _valhalla_segmented(start_latlng, finish_latlng, straight_miles):
    """Route a long trip as stitched Valhalla segments (one option)."""
    from .geometry import haversine_miles
    from .places import nearest_places

    segments = max(2, int(straight_miles // _VALHALLA_MAX_SEGMENT_MILES) + 1)
    (s_lat, s_lng), (f_lat, f_lng) = start_latlng, finish_latlng
    waypoint_candidates = []
    for i in range(1, segments):
        frac = i / segments
        mid = (s_lat + (f_lat - s_lat) * frac,
               s_lng + (f_lng - s_lng) * frac)
        waypoint_candidates.append(
            nearest_places(mid[0], mid[1], limit=_VALHALLA_WAYPOINT_TRIES))

    last_error = None
    for attempt in range(_VALHALLA_WAYPOINT_TRIES):
        points = [start_latlng]
        for candidates in waypoint_candidates:
            if attempt < len(candidates):
                c = candidates[attempt]
                points.append((c["lat"], c["lng"]))
        points.append(finish_latlng)
        legs = []
        total_length = 0.0
        total_time = 0.0
        try:
            for a, b in zip(points, points[1:]):
                if haversine_miles(a[0], a[1], b[0], b[1]) < 1.0:
                    continue  # waypoint collapsed onto an endpoint
                trip = _valhalla_call(a, b, alternates=0)[0]
                legs.extend(trip["legs"])
                total_length += float(trip["summary"]["length"])
                total_time += float(trip["summary"]["time"])
        except RoutingError as exc:
            last_error = exc
            logger.info("valhalla segment via waypoint set %d failed; "
                        "trying next", attempt + 1)
            continue
        if not legs:
            raise RoutingError(
                "No driving route found between the two locations.")
        merged = {"summary": {"length": total_length, "time": total_time},
                  "legs": legs}
        return [_parse_valhalla_trip(merged)]
    raise last_error or RoutingError(
        "No driving route found between the two locations.")


def _valhalla_routes(start_latlng, finish_latlng):
    """Route options from Valhalla (alternates: 2; long trips segmented)."""
    from .geometry import haversine_miles

    straight = haversine_miles(start_latlng[0], start_latlng[1],
                               finish_latlng[0], finish_latlng[1])
    if straight > _VALHALLA_MAX_SEGMENT_MILES:
        return _valhalla_segmented(start_latlng, finish_latlng, straight)
    try:
        trips = _valhalla_call(start_latlng, finish_latlng, alternates=2)
    except RoutingError:
        # A no-path answer on a long haul may be the distance cap in
        # disguise (the cap is theirs, our margin is approximate):
        # one segmented attempt before accepting the 422.
        if straight <= 600:
            raise
        logger.info("valhalla single call found no path on a %.0f mi "
                    "haul; trying segmented", straight)
        return _valhalla_segmented(start_latlng, finish_latlng, straight)
    return [_parse_valhalla_trip(trip) for trip in trips]


def get_routes(start_latlng, finish_latlng):
    """Return a list of route options from one routing lookup.

    Each option is (RoutePolyline, geojson, distance_miles,
    duration_s, steps). OSRM is tried first; on unavailability or a
    no-route answer the lookup falls back to Valhalla. Near-duplicate
    alternatives (same rounded distance and duration) are dropped.
    Raises RoutingError if no driving route exists between the
    points, UpstreamError if every routing provider is unavailable
    or malformed. Actual upstream attempts are counted for
    ``route_call_count()``.
    """
    key = route_cache_key(start_latlng, finish_latlng)
    cached = cache.get(key)
    if cached:
        logger.debug("route cache hit for %s", key)
        return cached

    try:
        parsed_routes = _osrm_routes(start_latlng, finish_latlng)
    except RoutingError:
        logger.info("OSRM found no route; trying Valhalla")
        try:
            parsed_routes = _valhalla_routes(start_latlng, finish_latlng)
        except UpstreamError:
            # OSRM was healthy and said no route; a Valhalla outage
            # does not change that domain answer.
            raise RoutingError(
                "No driving route found between the two locations.")
    except UpstreamError:
        logger.warning("OSRM unavailable; falling back to Valhalla")
        parsed_routes = _valhalla_routes(start_latlng, finish_latlng)

    routes = []
    seen = set()
    for parsed in parsed_routes:
        marker = (round(parsed[2], 1), round(parsed[3] / 60))
        if marker in seen:
            continue
        seen.add(marker)
        routes.append(parsed)
    if not routes:
        raise RoutingError("No driving route found between the two locations.")
    cache.set(key, routes)
    return routes


def get_route(start_latlng, finish_latlng):
    """Return the first (fastest) route option; see get_routes."""
    return get_routes(start_latlng, finish_latlng)[0]


# --- Road-network detours for chosen stops ----------------------------------
# The optimiser plans with corridor estimates (2 x perpendicular
# distance). For the stops a plan actually recommends, the detour is
# re-measured on the road network: route point -> station -> route
# point in one provider lookup (OSRM three-point route, Valhalla
# three-location route as fallback), cached per station + route
# point. Failures return None so the caller can fall back to the
# estimate plan and flag it — a detour lookup must never fail a plan.

def _detour_cache_key(route_point_latlng, station_latlng):
    (r_lat, r_lng), (s_lat, s_lng) = route_point_latlng, station_latlng
    raw = f"{r_lat:.4f},{r_lng:.4f}<->{s_lat:.4f},{s_lng:.4f}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"detour1:{digest[:32]}"


def _osrm_detour_miles(route_point_latlng, station_latlng):
    (r_lat, r_lng), (s_lat, s_lng) = route_point_latlng, station_latlng
    url = (
        f"{settings.OSRM_BASE_URL}/route/v1/driving/"
        f"{r_lng},{r_lat};{s_lng},{s_lat};{r_lng},{r_lat}"
    )
    _status, payload = get_json(
        url,
        params={"overview": "false", "steps": "false"},
        headers={"User-Agent": settings.HTTP_USER_AGENT},
        timeout=30,
        service="Routing",
        on_attempt=_count_attempt,
    )
    if not isinstance(payload, dict) or payload.get("code") != "Ok" \
            or not payload.get("routes"):
        raise RoutingError("No driving detour found.")
    return float(payload["routes"][0]["distance"]) / METERS_PER_MILE


def _valhalla_detour_miles(route_point_latlng, station_latlng):
    (r_lat, r_lng), (s_lat, s_lng) = route_point_latlng, station_latlng
    status, payload = post_json(
        f"{settings.VALHALLA_BASE_URL}/route",
        payload={
            "locations": [{"lat": r_lat, "lon": r_lng},
                          {"lat": s_lat, "lon": s_lng},
                          {"lat": r_lat, "lon": r_lng}],
            "costing": "auto",
            "directions_options": {"units": "miles"},
        },
        headers={"User-Agent": settings.HTTP_USER_AGENT},
        timeout=30,
        service="Routing",
        on_attempt=_count_attempt,
    )
    if not isinstance(payload, dict) or status == 400 \
            or "trip" not in payload:
        raise RoutingError("No driving detour found.")
    return float(payload["trip"]["summary"]["length"])


def road_detour_miles(route_point_latlng, station_latlng):
    """Round-trip road detour (route point -> station -> route point).

    Returns miles, or None when no provider can measure it (the
    caller falls back to the corridor estimate and flags the plan).
    Cached per station + route point; upstream attempts are counted
    for ``route_call_count()``.
    """
    key = _detour_cache_key(route_point_latlng, station_latlng)
    cached = cache.get(key)
    if cached is not None:
        return cached
    try:
        miles = _osrm_detour_miles(route_point_latlng, station_latlng)
    except (UpstreamError, RoutingError, KeyError, TypeError, ValueError):
        try:
            miles = _valhalla_detour_miles(
                route_point_latlng, station_latlng)
        except (UpstreamError, RoutingError, KeyError, TypeError,
                ValueError):
            logger.warning(
                "road detour unavailable for station %s; "
                "estimate will be used", station_latlng)
            return None
    cache.set(key, miles)
    return miles
