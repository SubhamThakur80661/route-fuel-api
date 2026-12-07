"""API tests with OSRM/Nominatim mocked out (no network in tests)."""
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from fuelroute.models import Station
from fuelroute.services.geometry import RoutePolyline

# A straight 900-mile route along latitude 35 from lng -100 to -84.5.
ROUTE_COORDS = [(35.0, -100.0 + i * 0.5) for i in range(32)]


def fake_route(start, finish):
    polyline = RoutePolyline(ROUTE_COORDS, total_miles=900.0)
    geojson = {
        "type": "LineString",
        "coordinates": [[lng, lat] for lat, lng in ROUTE_COORDS],
    }
    return polyline, geojson, 900.0, 13 * 3600


def fake_geocode(text):
    table = {
        "Start City": (35.0, -100.0, "Start City, USA"),
        "Finish City": (35.0, -84.5, "Finish City, USA"),
    }
    return table[text]


class RouteFuelApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        # Station near route mile ~450 (lng -92.25), cheap; one at ~300 pricey.
        Station.objects.create(
            opis_id="1", name="Cheap Stop", city="Midway", state="OK",
            price=Decimal("3.0000"), latitude=35.0, longitude=-92.25,
            geocode_precision=Station.PRECISION_NOMINATIM,
        )
        Station.objects.create(
            opis_id="2", name="Pricey Stop", city="Early", state="OK",
            price=Decimal("4.5000"), latitude=35.0, longitude=-94.83,
            geocode_precision=Station.PRECISION_NOMINATIM,
        )

    def test_health(self):
        resp = self.client.get("/api/health/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["stations_loaded"], 2)

    @patch("fuelroute.services.planner.geocode_place", side_effect=fake_geocode)
    @patch("fuelroute.services.planner.get_route", side_effect=fake_route)
    def test_plan_picks_cheap_station(self, _route, _geo):
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "Start City", "finish": "Finish City"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["route"]["distance_miles"], 900.0)
        self.assertEqual(len(data["fuel_stops"]), 1)
        self.assertEqual(data["fuel_stops"][0]["name"], "Cheap Stop")
        # ~450 mi on the starting tank (5 gal left), buy ~40 gal at $3.00.
        self.assertAlmostEqual(data["totals"]["fuel_cost_usd"], 120.0, delta=2.0)
        self.assertIn("geojson", data["route"])

    @patch("fuelroute.services.planner.geocode_place", side_effect=fake_geocode)
    @patch("fuelroute.services.planner.get_route", side_effect=fake_route)
    def test_infeasible_returns_422_with_segment(self, _route, _geo):
        Station.objects.all().delete()
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "Start City", "finish": "Finish City"},
            format="json",
        )
        self.assertEqual(resp.status_code, 422)
        self.assertIn("uncovered_segment_miles", resp.json()["detail"])

    def test_validation_error(self):
        resp = self.client.post("/api/route-fuel/", {"start": "X"}, format="json")
        self.assertEqual(resp.status_code, 400)
