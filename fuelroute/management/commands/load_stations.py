"""Load the OPIS fuel-prices CSV into the Station table (offline geocoding).

Pipeline:
1. Parse the CSV (8,151 rows).
2. Dedupe by OPIS Truckstop ID (6,738 unique stations). Where an OPIS ID
   appears with several prices (different racks), keep the lowest listed
   price — the price a driver would actually pay.
3. Geocode each station offline, best available precision first:
   a. Nominatim POI match from data/geocode_cache.json (produced by the
      one-off refinement job; matches the truck stop itself in OSM).
   b. GeoNames city centroid from data/city_centroids.json.
   c. Otherwise the station is stored without coordinates and excluded
      from routing (counted in the load report — never fabricated).

Runtime requests never geocode stations; this command is the only place
coordinates are assigned. Re-running it after the refinement cache grows
upgrades stations from city precision to POI precision.

Usage: python manage.py load_stations [--csv PATH]
"""
import csv
import json
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand

from fuelroute.models import Station


def load_csv_stations(csv_path):
    """Parse + dedupe the CSV. Returns {opis_id: station-dict}."""
    stations = {}
    with open(csv_path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            opis_id = row["OPIS Truckstop ID"].strip()
            price = Decimal(row["Retail Price"].strip())
            existing = stations.get(opis_id)
            if existing is None or price < existing["price"]:
                stations[opis_id] = {
                    "name": row["Truckstop Name"].strip(),
                    "address": row["Address"].strip(),
                    "city": row["City"].strip(),
                    "state": row["State"].strip(),
                    "price": price,
                }
    return stations


def assign_coordinates(stations, geocode_cache, centroids):
    """Attach (lat, lng, precision) to each station dict. Returns counts."""
    counts = {"nominatim": 0, "city": 0, "ungeocoded": 0}
    for opis_id, st in stations.items():
        cached = geocode_cache.get(opis_id, {})
        if cached.get("status") == "ok":
            st["latitude"], st["longitude"] = cached["lat"], cached["lng"]
            st["geocode_precision"] = Station.PRECISION_NOMINATIM
            counts["nominatim"] += 1
            continue
        centroid = centroids.get(f"{st['city'].lower()}|{st['state']}")
        if centroid:
            st["latitude"], st["longitude"] = centroid
            st["geocode_precision"] = Station.PRECISION_CITY
            counts["city"] += 1
        else:
            st["latitude"] = st["longitude"] = None
            st["geocode_precision"] = ""
            counts["ungeocoded"] += 1
    return counts


class Command(BaseCommand):
    help = "Load fuel stations from the OPIS CSV with offline geocoding."

    def add_arguments(self, parser):
        parser.add_argument("--csv", default=str(settings.FUEL_PRICES_CSV))

    def handle(self, *args, **options):
        stations = load_csv_stations(options["csv"])

        geocode_cache = {}
        if settings.GEOCODE_CACHE_JSON.exists():
            geocode_cache = json.loads(settings.GEOCODE_CACHE_JSON.read_text())
        centroids = json.loads(settings.CITY_CENTROIDS_JSON.read_text())

        counts = assign_coordinates(stations, geocode_cache, centroids)

        Station.objects.all().delete()
        Station.objects.bulk_create(
            [
                Station(opis_id=opis_id, **fields)
                for opis_id, fields in stations.items()
            ],
            batch_size=1000,
        )

        total = len(stations)
        self.stdout.write(
            f"Loaded {total} unique stations "
            f"(from 8,151 CSV rows, deduped by OPIS ID, lowest price kept)."
        )
        self.stdout.write(
            f"  POI-level coordinates (Nominatim): {counts['nominatim']}"
        )
        self.stdout.write(
            f"  City-centroid coordinates (GeoNames): {counts['city']}"
        )
        self.stdout.write(
            f"  Ungeocoded (excluded from routing): {counts['ungeocoded']}"
        )
        usable = counts["nominatim"] + counts["city"]
        self.stdout.write(
            f"  Usable for routing: {usable} ({usable / total:.1%} of stations)"
        )
