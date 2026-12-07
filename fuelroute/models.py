"""Station catalogue loaded from the OPIS fuel-prices CSV.

Coordinates come from offline geocoding (see the ``load_stations`` command):
Nominatim POI matches where available, otherwise the GeoNames city centroid.
``geocode_precision`` records which one was used so the API can be honest
about positional accuracy.
"""
from django.db import models


class Station(models.Model):
    PRECISION_NOMINATIM = "nominatim"  # matched the truck stop itself in OSM
    PRECISION_CITY = "city"            # city/town centroid (GeoNames)
    PRECISION_CHOICES = [
        (PRECISION_NOMINATIM, "Nominatim POI match"),
        (PRECISION_CITY, "City centroid"),
    ]

    opis_id = models.CharField(max_length=32, unique=True, db_index=True)
    name = models.CharField(max_length=255)
    address = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=128)
    state = models.CharField(max_length=8)
    price = models.DecimalField(max_digits=8, decimal_places=4)  # USD / gallon
    # Price-observation provenance: the CSV has no timestamps, so the
    # API discloses how many observations the mean came from and the
    # observed range instead of pretending the price is exact.
    price_observations = models.PositiveIntegerField(default=1)
    price_min = models.DecimalField(
        max_digits=8, decimal_places=4, null=True, blank=True)
    price_max = models.DecimalField(
        max_digits=8, decimal_places=4, null=True, blank=True)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    geocode_precision = models.CharField(
        max_length=16, choices=PRECISION_CHOICES, blank=True
    )

    class Meta:
        ordering = ["state", "city", "name"]

    def __str__(self):
        return f"{self.name} ({self.city}, {self.state}) ${self.price}"

    @property
    def is_geocoded(self):
        return self.latitude is not None and self.longitude is not None
