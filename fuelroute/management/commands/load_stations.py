"""Load the OPIS fuel-prices CSV into the Station table (offline geocoding).

Pipeline:
1. Parse the CSV (8,151 rows), stripping whitespace from every field.
2. Drop exact duplicate rows (all columns identical after stripping).
3. Keep US stations only (50 states + DC). The assignment scope is routes
   within the USA, so the 620 Canadian rows (AB/BC/MB/NB/NS/ON/QC/SK/YT)
   are excluded and counted in the import report.
4. Group the remaining rows by OPIS Truckstop ID (6,626 unique US
   stations). Multiple rows per ID are separate price observations
   without timestamps (568 US IDs have more than one; 487 of them
   disagree on price). With no observation date there is no principled
   way to prefer one observation over another, so the station price is
   the MEAN of its observed prices, rounded to 4 decimal places — the
   neutral estimator. Keeping the minimum instead would systematically
   understate trip cost by assuming the driver always catches the
   cheapest observation. Descriptive fields (name/address/city/state)
   come from the first observation seen for the ID.
5. Geocode each station offline, best available precision first:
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
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from fuelroute.models import Station
from fuelroute.services.us_boundary import in_usa

US_STATE_CODES = frozenset(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN "
    "MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA "
    "WA WV WI WY DC".split()
)

_PRICE_QUANTUM = Decimal("0.0001")  # Station.price is Decimal(8, 4)


def parse_csv_stations(csv_path):
    """Parse, clean and aggregate the CSV.

    Returns (stations, stats): stations maps OPIS ID -> station-dict
    (price = mean of that ID's price observations, 4 dp); stats holds
    the import-validation counters printed by the command.
    """
    stats = {
        "rows_read": 0,
        "exact_duplicates_dropped": 0,
        "non_us_excluded": 0,
        "us_rows_kept": 0,
        "unique_stations": 0,
        "ids_multiple_observations": 0,
        "ids_price_conflicts": 0,
        "invalid_price_rows": 0,
        "invalid_rows": 0,
        "descriptive_conflicts": 0,
    }
    seen_rows = set()
    observations = {}  # opis_id -> {"fields": {...}, "prices": [Decimal]}
    conflict_ids = set()

    with open(csv_path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        fieldnames = reader.fieldnames or []
        for raw in reader:
            stats["rows_read"] += 1
            row = {name: (raw.get(name) or "").strip() for name in fieldnames}

            exact_key = tuple(row[name] for name in fieldnames)
            if exact_key in seen_rows:
                stats["exact_duplicates_dropped"] += 1
                continue
            seen_rows.add(exact_key)

            state = row["State"].upper()
            if state not in US_STATE_CODES:
                stats["non_us_excluded"] += 1
                continue

            opis_id = row["OPIS Truckstop ID"]
            if not opis_id or not row["City"] or not row["Truckstop Name"]:
                stats["invalid_rows"] += 1
                continue
            try:
                price = Decimal(row["Retail Price"])
            except (InvalidOperation, ValueError):
                # Quarantine: a blank/non-numeric price must not crash
                # the load or silently become a station price.
                stats["invalid_price_rows"] += 1
                continue
            if price <= 0:
                stats["invalid_price_rows"] += 1
                continue
            stats["us_rows_kept"] += 1

            fields = {
                "name": row["Truckstop Name"],
                "address": row["Address"],
                "city": row["City"],
                "state": state,
            }
            entry = observations.get(opis_id)
            if entry is None:
                observations[opis_id] = {"fields": fields, "prices": [price]}
            else:
                if entry["fields"] != fields:
                    conflict_ids.add(opis_id)
                entry["prices"].append(price)

    stats["descriptive_conflicts"] = len(conflict_ids)
    stations = {}
    for opis_id, entry in observations.items():
        prices = entry["prices"]
        if len(prices) > 1:
            stats["ids_multiple_observations"] += 1
            if len(set(prices)) > 1:
                stats["ids_price_conflicts"] += 1
        mean_price = (sum(prices) / len(prices)).quantize(
            _PRICE_QUANTUM, rounding=ROUND_HALF_UP
        )
        stations[opis_id] = {
            **entry["fields"],
            "price": mean_price,
            "price_observations": len(prices),
            "price_min": min(prices),
            "price_max": max(prices),
        }

    stats["unique_stations"] = len(stations)
    return stations, stats


def load_csv_stations(csv_path):
    """Parse + aggregate the CSV. Returns {opis_id: station-dict}."""
    stations, _stats = parse_csv_stations(csv_path)
    return stations


def assign_coordinates(stations, geocode_cache, centroids):
    """Attach (lat, lng, precision) to each station dict. Returns counts.

    Cached POI matches are validated against the USA boundary before
    being trusted; a POI outside the USA is rejected (counted) and
    the station falls back to its city centroid.
    """
    counts = {"nominatim": 0, "city": 0, "ungeocoded": 0, "poi_rejected": 0}
    for opis_id, st in stations.items():
        cached = geocode_cache.get(opis_id, {})
        if cached.get("status") == "ok":
            try:
                lat, lng = float(cached["lat"]), float(cached["lng"])
            except (KeyError, TypeError, ValueError):
                lat = lng = None
            if lat is not None and in_usa(lat, lng):
                st["latitude"], st["longitude"] = lat, lng
                st["geocode_precision"] = Station.PRECISION_NOMINATIM
                counts["nominatim"] += 1
                continue
            counts["poi_rejected"] += 1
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
        stations, stats = parse_csv_stations(options["csv"])

        geocode_cache = {}
        if settings.GEOCODE_CACHE_JSON.exists():
            geocode_cache = json.loads(settings.GEOCODE_CACHE_JSON.read_text())
        centroids = json.loads(settings.CITY_CENTROIDS_JSON.read_text())

        counts = assign_coordinates(stations, geocode_cache, centroids)

        # Build every row first, then swap the catalogue atomically:
        # a failure mid-load must never leave an empty table behind.
        new_stations = [
            Station(opis_id=opis_id, **fields)
            for opis_id, fields in stations.items()
        ]
        with transaction.atomic():
            Station.objects.all().delete()
            Station.objects.bulk_create(new_stations, batch_size=1000)

        total = len(stations)
        usable = counts["nominatim"] + counts["city"]
        self.stdout.write("Import validation report:")
        self.stdout.write(f"  CSV rows read: {stats['rows_read']:,}")
        self.stdout.write(
            f"  Exact duplicate rows dropped: "
            f"{stats['exact_duplicates_dropped']:,}"
        )
        self.stdout.write(
            f"  Non-US rows excluded: {stats['non_us_excluded']:,}"
        )
        self.stdout.write(f"  US rows kept: {stats['us_rows_kept']:,}")
        self.stdout.write(f"  Unique US stations: {stats['unique_stations']:,}")
        self.stdout.write(
            f"  OPIS IDs with multiple price observations: "
            f"{stats['ids_multiple_observations']:,}"
        )
        self.stdout.write(
            f"  OPIS IDs with conflicting prices: "
            f"{stats['ids_price_conflicts']:,}"
        )
        self.stdout.write(
            f"  Invalid price rows quarantined: "
            f"{stats['invalid_price_rows']:,}"
        )
        self.stdout.write(
            f"  Invalid rows skipped (missing ID/city/name): "
            f"{stats['invalid_rows']:,}"
        )
        self.stdout.write(
            f"  OPIS IDs with descriptive conflicts: "
            f"{stats['descriptive_conflicts']:,}"
        )
        self.stdout.write(
            f"  Geocoded, POI-level (Nominatim): {counts['nominatim']:,}"
        )
        self.stdout.write(
            f"  POI matches rejected (outside USA): {counts['poi_rejected']:,}"
        )
        self.stdout.write(
            f"  Geocoded, city centroid (GeoNames): {counts['city']:,}"
        )
        self.stdout.write(
            f"  Unresolved (excluded from routing): {counts['ungeocoded']:,}"
        )
        self.stdout.write(
            f"  Stations loaded: {total:,} "
            f"(usable for routing: {usable:,}, {usable / total:.1%})"
        )
