import logging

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

from .models import Station
from .serializers import RouteFuelRequestSerializer
from .services.geocoding import GeocodeError, suggest_places
from .services.optimizer import InfeasibleRoute
from .services.planner import SameLocationError, plan_trip
from .services.routing import RoutingError
from .services.upstream import UpstreamError

logger = logging.getLogger("fuelroute")


class RoutePlanThrottle(ScopedRateThrottle):
    """Scoped anon throttle for route planning (30/min; see settings)."""

    scope = "route_plan"


class GeocodeSuggestThrottle(ScopedRateThrottle):
    """Scoped anon throttle for autocomplete (60/min; see settings)."""

    scope = "geocode_suggest"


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


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([RoutePlanThrottle])
def route_fuel(request):
    """Plan minimum-cost fuel stops for a US driving route.

    Body: {"start": "Dallas, TX", "finish": "Chicago, IL",
           "range_miles": 500, "mpg": 10, "corridor_miles": 5,
           "initial_fuel_fraction": 1.0, "arrival_reserve_gallons": 0}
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
        )
    except GeocodeError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    except SameLocationError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    except UpstreamError as exc:
        # Keep upstream detail in logs; clients get a generic message.
        logger.warning("Upstream failure: %s", exc)
        return Response(
            {"error": "A routing or geocoding service is temporarily "
                      "unavailable. Please retry shortly."},
            status=status.HTTP_502_BAD_GATEWAY)
    except RoutingError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
    except InfeasibleRoute as exc:
        return Response(
            {
                "error": str(exc),
                "detail": {
                    "uncovered_segment_miles": [round(exc.from_mile, 1), round(exc.to_mile, 1)],
                    "hint": "Increase corridor_miles or range_miles, or check "
                            "station coverage along this segment.",
                },
            },
            status=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )
    return Response(payload)


@api_view(["GET"])
@permission_classes([AllowAny])
@throttle_classes([GeocodeSuggestThrottle])
def geocode_suggest(request):
    """Autocomplete suggestions for US place names.

    GET /api/geocode-suggest/?q=dalla -> [{"label": ..., "lat": ..., "lng": ...}]
    Queries under 3 characters return an empty list.
    """
    try:
        suggestions = suggest_places(request.query_params.get("q", ""))
    except UpstreamError as exc:
        logger.warning("Upstream failure: %s", exc)
        return Response(
            {"error": "A geocoding service is temporarily unavailable. "
                      "Please retry shortly."},
            status=status.HTTP_502_BAD_GATEWAY)
    return Response(suggestions)


def demo(request):
    """Interactive map demo: calls the API and draws route + stops."""
    return render(request, "fuelroute/demo.html")
