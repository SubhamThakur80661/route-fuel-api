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
        max_value=25, help_text="Max one-way detour to a station (default 5).",
    )
