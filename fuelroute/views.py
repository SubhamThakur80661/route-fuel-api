import logging

from django.shortcuts import render
from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from .models import Station
from .serializers import RouteFuelRequestSerializer
from .services.geocoding import GeocodeError
from .services.optimizer import InfeasibleRoute
from .services.planner import SameLocationError, plan_trip
from .services.routing import RoutingError
from .services.upstream import UpstreamError

logger = logging.getLogger("fuelroute")


@api_view(["GET"])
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
def route_fuel(request):
    """Plan minimum-cost fuel stops for a US driving route.

    Body: {"start": "Dallas, TX", "finish": "Chicago, IL",
           "range_miles": 500, "mpg": 10, "corridor_miles": 5}
    """
    serializer = RouteFuelRequestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    try:
        payload = plan_trip(
            data["start"], data["finish"],
            data["range_miles"], data["mpg"], data["corridor_miles"],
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


def demo(request):
    """Interactive map demo: calls the API and draws route + stops."""
    return render(request, "fuelroute/demo.html")
