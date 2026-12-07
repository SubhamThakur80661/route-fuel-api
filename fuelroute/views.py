from django.shortcuts import render
from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from .models import Station
from .serializers import RouteFuelRequestSerializer
from .services.geocoding import GeocodeError
from .services.optimizer import InfeasibleRoute
from .services.planner import plan_trip
from .services.routing import RoutingError


@api_view(["GET"])
def health(request):
    """Liveness + catalogue size, handy for demos and uptime checks."""
    total = Station.objects.count()
    geocoded = Station.objects.filter(latitude__isnull=False).count()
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
