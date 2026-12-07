"""CSV loading: US filter, exact-dup removal, mean price, coordinates."""
import csv
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from fuelroute.management.commands.load_stations import (
    assign_coordinates,
    load_csv_stations,
    parse_csv_stations,
)
from django.test import TestCase

from fuelroute.models import Station

HEADER = ["OPIS Truckstop ID", "Truckstop Name", "Address", "City", "State",
          "Rack ID", "Retail Price"]


def write_csv(rows):
    fh = tempfile.NamedTemporaryFile(
        "w", suffix=".csv", delete=False, newline="", encoding="utf-8"
    )
    writer = csv.writer(fh)
    writer.writerow(HEADER)
    writer.writerows(rows)
    fh.close()
    return Path(fh.name)


class LoaderTests(unittest.TestCase):
    def test_mean_price_for_multiple_observations(self):
        # Two price observations for OPIS 20 (3.899, 3.799): the station
        # price is their mean, 3.8490 — not the minimum.
        path = write_csv([
            ["20", "PILOT TRAVEL CENTER #1243", "I-8, EXIT 119", "Gila Bend", "AZ", "930", "3.899"],
            ["20", "PILOT #1243", "I-8, EXIT 119", "Gila Bend", "AZ", "930", "3.799"],
            ["7", "WOODSHED OF BIG CABIN", "I-44, EXIT 283", "Big Cabin", "OK", "307", "3.007"],
        ])
        stations, stats = parse_csv_stations(path)
        self.assertEqual(len(stations), 2)
        self.assertEqual(stations["20"]["price"], Decimal("3.8490"))
        self.assertEqual(stations["7"]["price"], Decimal("3.0070"))
        self.assertEqual(stats["ids_multiple_observations"], 1)
        self.assertEqual(stats["ids_price_conflicts"], 1)
        # Descriptive fields come from the first observation seen.
        self.assertEqual(stations["20"]["name"], "PILOT TRAVEL CENTER #1243")
        # The name differs across observations: a descriptive conflict.
        self.assertEqual(stats["descriptive_conflicts"], 1)
        # Price uncertainty is preserved, not discarded.
        self.assertEqual(stations["20"]["price_observations"], 2)
        self.assertEqual(stations["20"]["price_min"], Decimal("3.799"))
        self.assertEqual(stations["20"]["price_max"], Decimal("3.899"))

    def test_mean_price_rounded_to_4dp(self):
        path = write_csv([
            ["5", "A", "Addr", "Town", "TX", "1", "3.11111"],
            ["5", "A", "Addr", "Town", "TX", "1", "3.22222"],
            ["5", "A", "Addr", "Town", "TX", "1", "3.33333"],
        ])
        stations = load_csv_stations(path)
        # Mean of 3.11111, 3.22222, 3.33333 is 3.22222 -> 3.2222 at 4 dp.
        self.assertEqual(stations["5"]["price"], Decimal("3.2222"))

    def test_filters_non_us_rows(self):
        path = write_csv([
            ["1", "US STOP", "Addr", "Dallas", "TX", "1", "3.000"],
            ["2", "ONTARIO STOP", "Addr", "Toronto", "ON", "1", "4.000"],
            ["3", "ALBERTA STOP", "Addr", "Calgary", "AB", "1", "4.100"],
            ["4", "CALIFORNIA STOP", "Addr", "Fresno", "CA", "1", "3.500"],
            ["5", "DC STOP", "Addr", "Washington", "DC", "1", "3.600"],
        ])
        stations, stats = parse_csv_stations(path)
        # Canadian provinces (ON/AB) are excluded; CA = California stays.
        self.assertEqual(sorted(stations), ["1", "4", "5"])
        self.assertEqual(stats["rows_read"], 5)
        self.assertEqual(stats["non_us_excluded"], 2)
        self.assertEqual(stats["us_rows_kept"], 3)
        self.assertEqual(stats["unique_stations"], 3)

    def test_exact_duplicates_dropped_and_not_double_counted(self):
        path = write_csv([
            ["9", "STOP", "Addr", "Town", "OK", "7", "3.000"],
            ["9", "STOP", "Addr", "Town", "OK", "7", "3.000"],
            ["9", "STOP", "Addr", "Town", "OK", "7", "4.000"],
        ])
        stations, stats = parse_csv_stations(path)
        self.assertEqual(stats["exact_duplicates_dropped"], 1)
        self.assertEqual(stats["us_rows_kept"], 2)
        # Mean over distinct observations (3.000, 4.000), not (3, 3, 4).
        self.assertEqual(stations["9"]["price"], Decimal("3.5000"))

    def test_whitespace_stripped(self):
        path = write_csv([
            ["3", "  PILOT #1  ", "  I-8 EXIT 119 ", " Gila Bend", " AZ ", "930", "3.899"],
        ])
        stations = load_csv_stations(path)
        self.assertEqual(stations["3"]["name"], "PILOT #1")
        self.assertEqual(stations["3"]["address"], "I-8 EXIT 119")
        self.assertEqual(stations["3"]["city"], "Gila Bend")
        self.assertEqual(stations["3"]["state"], "AZ")

    def test_coordinate_assignment_priority_and_counts(self):
        stations = {
            "1": {"name": "A", "city": "Gila Bend", "state": "AZ", "price": Decimal("3.9")},
            "2": {"name": "B", "city": "Big Cabin", "state": "OK", "price": Decimal("3.0")},
            "3": {"name": "C", "city": "Nowhere", "state": "ZZ", "price": Decimal("3.5")},
        }
        cache = {"1": {"status": "ok", "lat": 32.93, "lng": -112.67}}
        centroids = {"big cabin|OK": [36.54, -95.22]}
        counts = assign_coordinates(stations, cache, centroids)
        self.assertEqual(counts, {"nominatim": 1, "city": 1,
                                  "ungeocoded": 1, "poi_rejected": 0})
        self.assertEqual(stations["1"]["geocode_precision"], Station.PRECISION_NOMINATIM)
        self.assertEqual(stations["2"]["geocode_precision"], Station.PRECISION_CITY)
        self.assertIsNone(stations["3"]["latitude"])

    def test_invalid_price_rows_quarantined_not_crash(self):
        path = write_csv([
            ["1", "GOOD", "Addr", "Dallas", "TX", "1", "3.000"],
            ["2", "BLANK PRICE", "Addr", "Dallas", "TX", "1", ""],
            ["3", "TEXT PRICE", "Addr", "Dallas", "TX", "1", "N/A"],
            ["4", "ZERO PRICE", "Addr", "Dallas", "TX", "1", "0"],
            ["", "NO ID", "Addr", "Dallas", "TX", "1", "3.100"],
            ["5", "", "Addr", "Dallas", "TX", "1", "3.100"],
        ])
        stations, stats = parse_csv_stations(path)
        self.assertEqual(list(stations.keys()), ["1"])
        self.assertEqual(stats["invalid_price_rows"], 3)
        self.assertEqual(stats["invalid_rows"], 2)
        self.assertEqual(stats["us_rows_kept"], 1)

    def test_poi_outside_usa_rejected_falls_back_to_centroid(self):
        stations = {"9": {"name": "X", "address": "", "city": "Dallas",
                          "state": "TX", "price": Decimal("3.0")}}
        cache = {"9": {"status": "ok", "lat": 43.65, "lng": -79.38}}  # Toronto
        counts = assign_coordinates(
            stations, cache, {"dallas|TX": (32.7767, -96.7970)})
        self.assertEqual(counts["poi_rejected"], 1)
        self.assertEqual(counts["city"], 1)
        self.assertEqual(stations["9"]["geocode_precision"],
                         Station.PRECISION_CITY)


class LoaderAtomicityTests(TestCase):
    """The catalogue swap is atomic: a failed reload keeps old data."""

    def test_failed_reload_keeps_existing_catalogue(self):
        from django.core.management import call_command

        Station.objects.create(
            opis_id="old1", name="Old Stop", city="Dallas", state="TX",
            price=Decimal("3.0000"), latitude=32.7767, longitude=-96.7970,
            geocode_precision=Station.PRECISION_CITY)
        path = write_csv([
            ["1", "NEW STOP", "Addr", "Dallas", "TX", "1", "3.000"],
        ])

        def boom(*args, **kwargs):
            raise RuntimeError("bulk_create exploded")

        original = Station.objects.bulk_create
        Station.objects.bulk_create = boom
        try:
            with self.assertRaises(RuntimeError):
                call_command("load_stations", csv=str(path), verbosity=0)
        finally:
            Station.objects.bulk_create = original
        # Delete + insert rolled back: the old catalogue survives.
        self.assertTrue(Station.objects.filter(opis_id="old1").exists())
        self.assertFalse(Station.objects.filter(opis_id="1").exists())


if __name__ == "__main__":
    unittest.main()
