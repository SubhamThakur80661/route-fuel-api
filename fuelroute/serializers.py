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
    start_label = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=200,
        help_text="Human-readable start label (e.g. from autocomplete); "
                  "echoed as start.query instead of raw coordinates.",
    )
    finish_label = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=200,
        help_text="Human-readable finish label; echoed as finish.query.",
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
    min_stop_arrival_gallons = serializers.FloatField(
        required=False, default=0.0, min_value=0.0, max_value=500,
        help_text="Minimum gallons in the tank on arrival at every "
                  "stop (default 0; Safe plans use 2).",
    )
    min_purchase_gallons = serializers.FloatField(
        required=False, default=0.0, min_value=0.0, max_value=500,
        help_text="Purchases are rounded up to at least this many "
                  "gallons, capped by tank space (default 0).",
    )
    stop_penalty_usd = serializers.FloatField(
        required=False, default=0.0, min_value=0.0, max_value=1000,
        help_text="Fixed cost per stop in the optimiser objective, so "
                  "micro-stops must earn their place (default 0).",
    )
    exclude_station_ids = serializers.ListField(
        child=serializers.CharField(max_length=32),
        required=False, default=list,
        help_text="OPIS station IDs to exclude (e.g. skipped stops).",
    )
    route_index = serializers.IntegerField(
        required=False, allow_null=True, default=None, min_value=0,
        help_text="Select a specific route alternative by index "
                  "(default: cheapest-fuel alternative).",
    )
    geometry = serializers.ChoiceField(
        choices=["full", "simplified", "none"],
        required=False, default="full",
        help_text="Route geometry detail: full GeoJSON, simplified "
                  "(Douglas-Peucker, ~45 m tolerance), or none.",
    )
    strategy = serializers.ChoiceField(
        choices=["cheapest", "fewest_stops", "balanced"],
        required=False, default="cheapest",
        help_text="Planning strategy: cheapest (min spend, default), "
                  "fewest_stops (fewest stops, then cheapest), or "
                  "balanced (spend + $8/stop + $1.00/detour-mile, "
                  "10% arrival reserve, ≥3-gal purchases).",
    )
    tank_gallons = serializers.FloatField(
        required=False, allow_null=True, default=None,
        min_value=2, max_value=500,
        help_text="Tank capacity in gallons. When given, range is "
                  "derived as tank_gallons × mpg (tank input mode).",
    )
    starting_fuel_pct = serializers.FloatField(
        required=False, allow_null=True, default=None,
        min_value=0, max_value=100,
        help_text="Starting fuel as a percent of the tank (0–100); "
                  "overrides initial_fuel_fraction when given.",
    )
    arrival_reserve_pct = serializers.FloatField(
        required=False, allow_null=True, default=None,
        min_value=0, max_value=100,
        help_text="Arrival reserve as a percent of the tank (0–100); "
                  "raises arrival_reserve_gallons. Balanced "
                  "defaults to 10%.",
    )

    def validate(self, attrs):
        # Tank input mode: tank_gallons × mpg defines the range.
        if attrs.get("tank_gallons") is not None:
            derived_range = attrs["tank_gallons"] * attrs["mpg"]
            if not 10 <= derived_range <= 3000:
                raise serializers.ValidationError({
                    "tank_gallons": (
                        f"tank_gallons × mpg gives a "
                        f"{derived_range:.0f}-mile range; it must be "
                        "between 10 and 3000 miles."),
                })
            attrs["range_miles"] = derived_range
        if attrs.get("starting_fuel_pct") is not None:
            attrs["initial_fuel_fraction"] = (
                attrs["starting_fuel_pct"] / 100.0)
        tank_gallons = attrs["range_miles"] / attrs["mpg"]
        for field in ("arrival_reserve_gallons",
                      "min_stop_arrival_gallons",
                      "min_purchase_gallons"):
            if attrs[field] > tank_gallons:
                raise serializers.ValidationError({
                    field: (
                        f"{field} ({attrs[field]:g} gal) exceeds the "
                        f"tank capacity ({tank_gallons:.1f} gal)."),
                })
        return attrs
