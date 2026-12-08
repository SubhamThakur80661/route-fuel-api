import logging
import math

from django.shortcuts import render
from rest_framework import status
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
)
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from .exceptions import error_envelope
from .models import Station
from .serializers import RouteFuelRequestSerializer
from .services.geocoding import GeocodeError, suggest_places
from .services.geometry import simplify_coords
from .services.optimizer import InfeasibleRoute
from .services.planner import CoverageError, SameLocationError, plan_trip
from .services.routing import RoutingError
from .services.upstream import UpstreamError

logger = logging.getLogger("fuelroute")


class RoutePlanThrottle(ScopedRateThrottle):
    """Scoped anon throttle for route planning (30/min; see settings)."""

    scope = "route_plan"


class GeocodeSuggestThrottle(ScopedRateThrottle):
    """Scoped anon throttle for autocomplete (60/min; see settings)."""

    scope = "geocode_suggest"


def _error(code, message, http_status, detail=None):
    return Response(error_envelope(code, message, detail=detail),
                    status=http_status)


@api_view(["GET"])
@permission_classes([AllowAny])
@throttle_classes([])  # liveness checks must never be throttled
def health(request):
    """Liveness + catalogue size, handy for demos and uptime checks."""
    total = Station.objects.count()
    geocoded = Station.objects.filter(latitude__isnull=False).count()
    if total == 0:
        return Response(
            {"status": "degraded", "stations_loaded": 0,
             "stations_geocoded": geocoded},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    return Response(
        {"status": "ok", "stations_loaded": total, "stations_geocoded": geocoded}
    )


def _infeasible_response(exc):
    """User-language 422 for an infeasible fuel plan.

    Includes the uncovered segment, a suggested tank range that
    clears it, and the (simplified) route geometry so the demo can
    highlight the gap on the map.
    """
    gap = exc.to_mile - exc.from_mile
    if exc.reason == "starting_fuel":
        message = str(exc)
        detail = {
            "uncovered_segment_miles": [round(exc.from_mile, 1),
                                        round(exc.to_mile, 1)],
            "gap_miles": round(gap, 1),
            "hint": "Increase initial_fuel_fraction or start at a station.",
        }
    else:
        suggested = max(int(math.ceil(gap)) + 1,
                        int(math.ceil(gap * 1.1 / 5.0)) * 5)
        message = (
            f"No station is reachable between mile {exc.from_mile:.0f} "
            f"and mile {exc.to_mile:.0f} — a {gap:.0f}-mile gap. "
            f"Increase tank range to at least {int(math.ceil(gap)) + 1} mi, "
            "or allow longer detours."
        )
        detail = {
            "uncovered_segment_miles": [round(exc.from_mile, 1),
                                        round(exc.to_mile, 1)],
            "gap_miles": round(gap, 1),
            "suggested_range_miles": suggested,
            "hint": "Increase tank range or corridor_miles, or check "
                    "station coverage along this segment.",
        }
    route_tuple = getattr(exc, "route_tuple", None)
    if route_tuple is not None:
        geojson = route_tuple[1]
        coords = [(lat, lng) for lng, lat in geojson["coordinates"]]
        detail["route_geojson"] = {
            "type": "LineString",
            "coordinates": [[lng, lat]
                            for lat, lng in simplify_coords(coords)],
        }
        detail["route_distance_miles"] = round(route_tuple[2], 1)
    return _error("infeasible_route", message,
                  status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail)


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([RoutePlanThrottle])
def route_fuel(request):
    """Plan minimum-cost fuel stops for a US driving route.

    Body: {"start": "Dallas, TX", "finish": "Chicago, IL",
           "range_miles": 500, "mpg": 10, "corridor_miles": 5,
           "initial_fuel_fraction": 1.0, "arrival_reserve_gallons": 0,
           "geometry": "simplified"}
    One routing call returns up to three alternatives; the response
    selects the cheapest-fuel one (or ``route_index``) and includes
    every alternative's plan.
    """
    serializer = RouteFuelRequestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    try:
        payload = plan_trip(
            data["start"], data["finish"],
            data["range_miles"], data["mpg"], data["corridor_miles"],
            initial_fuel_fraction=data["initial_fuel_fraction"],
            arrival_reserve_gallons=data["arrival_reserve_gallons"],
            start_label=data["start_label"] or None,
            finish_label=data["finish_label"] or None,
            min_stop_arrival_gallons=data["min_stop_arrival_gallons"],
            min_purchase_gallons=data["min_purchase_gallons"],
            stop_penalty_usd=data["stop_penalty_usd"],
            exclude_station_ids=data["exclude_station_ids"],
            route_index=data["route_index"],
            geometry=data["geometry"],
            strategy=data["strategy"],
            arrival_reserve_pct=(
                data["arrival_reserve_pct"] / 100.0
                if data["arrival_reserve_pct"] is not None else None),
            tank_input_mode=(
                "tank" if data["tank_gallons"] is not None else "range"),
        )
    except GeocodeError as exc:
        code = ("outside_usa" if "outside the USA" in str(exc)
                else "geocoding_failed")
        detail = {"field": exc.field} if exc.field else None
        return _error(code, str(exc), status.HTTP_400_BAD_REQUEST,
                      detail=detail)
    except SameLocationError as exc:
        return _error("same_location", str(exc),
                      status.HTTP_400_BAD_REQUEST)
    except CoverageError as exc:
        return _error("outside_coverage", str(exc),
                      status.HTTP_422_UNPROCESSABLE_ENTITY)
    except UpstreamError as exc:
        # Keep upstream detail in logs; clients get a generic message.
        logger.warning("Upstream failure: %s", exc)
        return _error(
            "upstream_unavailable",
            "A routing or geocoding service is temporarily "
            "unavailable. Please retry shortly.",
            status.HTTP_502_BAD_GATEWAY)
    except RoutingError as exc:
        return _error("routing_failed", str(exc),
                      status.HTTP_422_UNPROCESSABLE_ENTITY)
    except InfeasibleRoute as exc:
        return _infeasible_response(exc)
    return Response(payload)


@api_view(["GET"])
@permission_classes([AllowAny])
@throttle_classes([GeocodeSuggestThrottle])
def geocode_suggest(request):
    """Autocomplete suggestions for US place names.

    GET /api/geocode-suggest/?q=chic ->
    [{"name": "Chicago", "state": "IL", "label": "Chicago, IL",
      "lat": ..., "lng": ..., "type": "city"}]
    Local index first (prefix + population ranking); Nominatim
    fallback when the index has fewer than 3 hits. Queries under 3
    characters return an empty list.
    """
    try:
        suggestions = suggest_places(request.query_params.get("q", ""))
    except UpstreamError as exc:
        logger.warning("Upstream failure: %s", exc)
        return _error(
            "upstream_unavailable",
            "A geocoding service is temporarily unavailable. "
            "Please retry shortly.",
            status.HTTP_502_BAD_GATEWAY)
    return Response(suggestions)


def demo(request):
    """Interactive map demo: calls the API and draws route + stops."""
    return render(request, "fuelroute/demo.html")
