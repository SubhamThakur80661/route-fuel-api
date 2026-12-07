from django.conf import settings
from rest_framework import serializers


class RouteFuelRequestSerializer(serializers.Serializer):
    start = serializers.CharField(
        max_length=200,
        help_text="Start location: place name (e.g. 'Dallas, TX') or 'lat,lng'."
    )
    finish = serializers.CharField(
        max_length=200,
        help_text="Finish location: place name or 'lat,lng'."
    )
    range_miles = serializers.FloatField(
        required=False, default=settings.DEFAULT_RANGE_MILES, min_value=50,
        max_value=1500, help_text="Miles per full tank (default 500).",
    )
    mpg = serializers.FloatField(
        required=False, default=settings.DEFAULT_MPG, min_value=3,
        max_value=40, help_text="Fuel economy, miles per gallon (default 10).",
    )
    corridor_miles = serializers.FloatField(
        required=False, default=settings.DEFAULT_CORRIDOR_MILES, min_value=1,
        max_value=25,
        help_text="Max one-way straight-line distance from the route to a "
                  "station (default 5); detour fuel is included in the plan.",
    )
    initial_fuel_fraction = serializers.FloatField(
        required=False, default=1.0, min_value=0.0, max_value=1.0,
        help_text="Fraction of a full tank on board at departure "
                  "(default 1.0 = full tank).",
    )
    arrival_reserve_gallons = serializers.FloatField(
        required=False, default=0.0, min_value=0.0, max_value=500,
        help_text="Gallons that must remain in the tank on arrival "
                  "(default 0).",
    )

    def validate(self, attrs):
        tank_gallons = attrs["range_miles"] / attrs["mpg"]
        if attrs["arrival_reserve_gallons"] > tank_gallons:
            raise serializers.ValidationError({
                "arrival_reserve_gallons": (
                    f"Arrival reserve ({attrs['arrival_reserve_gallons']:g} gal) "
                    f"exceeds the tank capacity ({tank_gallons:.1f} gal)."),
            })
        return attrs
