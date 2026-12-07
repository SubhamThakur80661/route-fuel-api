"""CSV loading: dedupe by OPIS ID, lowest price wins, coordinate assignment."""
import csv
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from fuelroute.management.commands.load_stations import (
    assign_coordinates,
    load_csv_stations,
)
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
    def test_dedupes_by_opis_keeping_lowest_price(self):
        path = write_csv([
            ["20", "PILOT TRAVEL CENTER #1243", "I-8, EXIT 119", "Gila Bend", "AZ", "930", "3.899"],
            ["20", "PILOT #1243", "I-8, EXIT 119", "Gila Bend", "AZ", "930", "3.799"],
            ["7", "WOODSHED OF BIG CABIN", "I-44, EXIT 283", "Big Cabin", "OK", "307", "3.007"],
        ])
        stations = load_csv_stations(path)
        self.assertEqual(len(stations), 2)
        self.assertEqual(stations["20"]["price"], Decimal("3.799"))

    def test_coordinate_assignment_priority_and_counts(self):
        stations = {
            "1": {"name": "A", "city": "Gila Bend", "state": "AZ", "price": Decimal("3.9")},
            "2": {"name": "B", "city": "Big Cabin", "state": "OK", "price": Decimal("3.0")},
            "3": {"name": "C", "city": "Nowhere", "state": "ZZ", "price": Decimal("3.5")},
        }
        cache = {"1": {"status": "ok", "lat": 32.93, "lng": -112.67}}
        centroids = {"big cabin|OK": [36.54, -95.22]}
        counts = assign_coordinates(stations, cache, centroids)
        self.assertEqual(counts, {"nominatim": 1, "city": 1, "ungeocoded": 1})
        self.assertEqual(stations["1"]["geocode_precision"], Station.PRECISION_NOMINATIM)
        self.assertEqual(stations["2"]["geocode_precision"], Station.PRECISION_CITY)
        self.assertIsNone(stations["3"]["latitude"])


if __name__ == "__main__":
    unittest.main()
