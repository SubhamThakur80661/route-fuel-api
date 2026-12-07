"""Driving routes via the public OSRM router (OpenStreetMap data).

Exactly one OSRM call per uncached request. The call asks for up to
three route alternatives (``alternatives=3``) so the planner can
compare fuel cost across routes without extra external calls.
Responses are cached by rounded coordinates, so repeat requests make
zero external calls. OSRM public instance fair use: reasonable
request volume, no bulk use.
"""
import hashlib
import logging
import re

from django.conf import settings
from django.core.cache import cache

from .geometry import RoutePolyline, decimate
from .upstream import UpstreamError, get_json

logger = logging.getLogger(__name__)

METERS_PER_MILE = 1609.344


class RoutingError(Exception):
    """Raised when OSRM cannot produce a route (HTTP 422)."""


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


def _parse_steps(route):
    """Flatten legs[].steps[] into display steps, merging tiny
    consecutive steps on the same road and capping the count."""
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


def get_routes(start_latlng, finish_latlng):
    """Return a list of route options from ONE OSRM call.

    Each option is (RoutePolyline, geojson, distance_miles,
    duration_s, steps). OSRM is asked for up to three alternatives;
    near-duplicates (same rounded distance and duration) are
    dropped. Raises RoutingError if no driving route exists between
    the points, UpstreamError if the routing service is unavailable
    or malformed.
    """
    (s_lat, s_lng), (f_lat, f_lng) = start_latlng, finish_latlng
    key = route_cache_key(start_latlng, finish_latlng)
    cached = cache.get(key)
    if cached:
        logger.debug("route cache hit for %s", key)
        return cached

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
    )

    if not isinstance(payload, dict):
        logger.warning("routing payload is not an object: %r", type(payload))
        raise UpstreamError("Routing service returned a malformed response.")
    if payload.get("code") != "Ok" or not payload.get("routes"):
        raise RoutingError("No driving route found between the two locations.")

    routes = []
    seen = set()
    for raw_route in payload["routes"][:3]:
        parsed = _parse_route(raw_route)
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
