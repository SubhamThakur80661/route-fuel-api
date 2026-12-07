"""API tests with OSRM/Nominatim mocked out (no network in tests)."""
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from fuelroute.models import Station
from fuelroute.services.geometry import RoutePolyline
from fuelroute.services.upstream import UpstreamError

# A straight 900-mile route along latitude 35 from lng -100 to -84.5.
ROUTE_COORDS = [(35.0, -100.0 + i * 0.5) for i in range(32)]


FAKE_STEPS = [
    {"instruction": "Head east on I-40", "road_name": "I-40",
     "distance_miles": 450.0, "maneuver_type": "depart",
     "modifier": "east", "latitude": 35.0, "longitude": -100.0},
    {"instruction": "Merge onto I-55 N", "road_name": "I-55 N",
     "distance_miles": 449.9, "maneuver_type": "merge",
     "modifier": "slight right", "latitude": 35.0, "longitude": -92.25},
    {"instruction": "Arrive at your destination", "road_name": "",
     "distance_miles": 0.0, "maneuver_type": "arrive",
     "modifier": "", "latitude": 35.0, "longitude": -84.5},
]


def fake_route(start, finish):
    polyline = RoutePolyline(ROUTE_COORDS, total_miles=900.0)
    geojson = {
        "type": "LineString",
        "coordinates": [[lng, lat] for lat, lng in ROUTE_COORDS],
    }
    return polyline, geojson, 900.0, 13 * 3600, FAKE_STEPS


def fake_short_route(start, finish):
    # 300-mile route: inside the default 500-mile tank range.
    coords = ROUTE_COORDS[:11]
    polyline = RoutePolyline(coords, total_miles=300.0)
    geojson = {
        "type": "LineString",
        "coordinates": [[lng, lat] for lat, lng in coords],
    }
    return polyline, geojson, 300.0, 5 * 3600, FAKE_STEPS


def fake_geocode(text):
    table = {
        "Start City": (35.0, -100.0, "Start City, USA"),
        "Finish City": (35.0, -84.5, "Finish City, USA"),
    }
    return table[text]


class RouteFuelApiTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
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

    def test_health_degraded_when_catalogue_empty(self):
        Station.objects.all().delete()
        resp = self.client.get("/api/health/")
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["status"], "degraded")
        self.assertEqual(resp.json()["stations_loaded"], 0)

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
        self.assertEqual(len(data["route"]["steps"]), 3)
        self.assertEqual(data["route"]["steps"][0]["instruction"],
                         "Head east on I-40")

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
        self.assertIn("error", resp.json())

    @patch("fuelroute.services.planner.geocode_place", side_effect=fake_geocode)
    @patch("fuelroute.services.planner.get_route", side_effect=fake_route)
    def test_cache_hit_rebuilds_identity(self, _route, _geo):
        first = self.client.post(
            "/api/route-fuel/",
            {"start": "Start City", "finish": "Finish City"},
            format="json",
        )
        self.assertEqual(first.json()["meta"]["cache"], "miss")
        # Same coordinates via a different query string: cache hit, but
        # start/finish must reflect THIS request, not the cached one.
        def alias_geocode(text):
            table = {
                "Start City": (35.0, -100.0, "Start City, USA"),
                "start city, usa": (35.0, -100.0, "Start City, USA"),
                "Finish City": (35.0, -84.5, "Finish City, USA"),
            }
            return table[text]

        with patch("fuelroute.services.planner.geocode_place",
                   side_effect=alias_geocode):
            second = self.client.post(
                "/api/route-fuel/",
                {"start": "start city, usa", "finish": "Finish City"},
                format="json",
            )
        data = second.json()
        self.assertEqual(data["meta"]["cache"], "hit")
        self.assertEqual(data["start"]["query"], "start city, usa")
        self.assertEqual(data["totals"], first.json()["totals"])
        self.assertEqual(data["fuel_stops"], first.json()["fuel_stops"])

    def test_totals_equal_sum_of_rounded_stop_costs(self):
        with patch("fuelroute.services.planner.geocode_place",
                   side_effect=fake_geocode), \
             patch("fuelroute.services.planner.get_route",
                   side_effect=fake_route):
            resp = self.client.post(
                "/api/route-fuel/",
                {"start": "Start City", "finish": "Finish City"},
                format="json",
            )
        data = resp.json()
        self.assertAlmostEqual(
            sum(s["cost_usd"] for s in data["fuel_stops"]),
            data["totals"]["fuel_cost_usd"], places=2)
        tank = data["parameters"]["tank_gallons"]
        reconciled = (tank + data["totals"]["gallons_purchased"]
                      - data["totals"]["gallons_consumed"])
        self.assertAlmostEqual(
            reconciled,
            data["totals"]["fuel_remaining_on_arrival_gallons"], delta=0.05)

    @patch("fuelroute.services.planner.geocode_place", side_effect=fake_geocode)
    @patch("fuelroute.services.planner.get_route", side_effect=fake_short_route)
    def test_zero_stop_trip_still_has_consumption_cost(self, _route, _geo):
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "Start City", "finish": "Finish City"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        totals = resp.json()["totals"]
        self.assertEqual(totals["stops"], 0)
        self.assertEqual(totals["fuel_cost_usd"], 0.0)
        # 300 mi at 10 mpg burns 30 gal, valued at the catalogue mean
        # price (stations at $3.00 and $4.50 → $3.75/gal).
        self.assertGreater(totals["consumption_cost_usd"], 0)
        self.assertAlmostEqual(totals["consumption_cost_usd"], 112.50,
                               delta=1.0)
        self.assertAlmostEqual(
            totals["cost_per_mile_usd"],
            totals["consumption_cost_usd"]
            / totals["miles_driven_incl_detours"],
            delta=0.001)

    @patch("fuelroute.services.planner.geocode_place", side_effect=fake_geocode)
    @patch("fuelroute.services.planner.get_route", side_effect=fake_route)
    def test_consumption_cost_uses_weighted_average_price(self, _route, _geo):
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "Start City", "finish": "Finish City"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        totals = resp.json()["totals"]
        self.assertGreater(totals["gallons_purchased"], 0)
        weighted_avg = (totals["fuel_cost_usd"]
                        / totals["gallons_purchased"])
        self.assertAlmostEqual(
            totals["consumption_cost_usd"],
            totals["gallons_consumed"] * weighted_avg, delta=0.05)
        self.assertAlmostEqual(
            totals["cost_per_mile_usd"],
            totals["consumption_cost_usd"]
            / totals["miles_driven_incl_detours"],
            delta=0.001)
        # Single stop at $3.00/gal → 90 gal burned ≈ $270 trip cost.
        self.assertAlmostEqual(totals["consumption_cost_usd"], 270.0,
                               delta=3.0)

    def test_non_us_coordinates_return_400(self):
        # London coordinates: valid lat,lng but outside the USA.
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "51.5074,-0.1278", "finish": "35.0,-100.0"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("outside the USA", resp.json()["error"])

    def test_same_start_and_finish_return_400(self):
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "35.0,-100.0", "finish": "35.0,-100.0"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"],
                         "Start and finish are the same location.")

    def test_start_finish_within_a_mile_return_400(self):
        # ~0.07 miles apart: still the same location for trip purposes.
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "35.0,-100.0", "finish": "35.001,-100.0"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"],
                         "Start and finish are the same location.")

    @patch("fuelroute.services.planner.get_route", side_effect=fake_route)
    def test_coordinate_input_makes_no_geocode_calls(self, _route):
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "35.0,-100.0", "finish": "35.0,-84.5"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["meta"]["external_calls"],
                         {"geocodes": 0, "routes": 1})

    @patch("fuelroute.services.planner.geocode_place", side_effect=fake_geocode)
    @patch("fuelroute.services.planner.get_route", side_effect=fake_route)
    def test_meta_external_calls_and_price_source(self, _route, _geo):
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "Start City", "finish": "Finish City"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        meta = resp.json()["meta"]
        self.assertEqual(meta["external_calls"], {"geocodes": 2, "routes": 1})
        self.assertEqual(
            meta["price_source"],
            "OPIS dataset supplied with the assignment (observation date "
            "and fuel type not specified; treated as USD/gallon)")

        # Plan cache hit: no route call is made for the repeat request.
        second = self.client.post(
            "/api/route-fuel/",
            {"start": "Start City", "finish": "Finish City"},
            format="json",
        )
        meta2 = second.json()["meta"]
        self.assertEqual(meta2["cache"], "hit")
        self.assertEqual(meta2["external_calls"]["routes"], 0)
        self.assertEqual(meta2["price_source"], meta["price_source"])

    @patch("fuelroute.services.planner.geocode_place",
           side_effect=UpstreamError("Geocoding service unavailable: boom"))
    def test_upstream_geocode_error_returns_502(self, _geo):
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "Start City", "finish": "Finish City"},
            format="json",
        )
        self.assertEqual(resp.status_code, 502)
        self.assertIn("error", resp.json())

    @patch("fuelroute.services.planner.geocode_place", side_effect=fake_geocode)
    @patch("fuelroute.services.planner.get_route",
           side_effect=UpstreamError("Routing service unavailable: boom"))
    def test_upstream_routing_error_returns_502(self, _route, _geo):
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "Start City", "finish": "Finish City"},
            format="json",
        )
        self.assertEqual(resp.status_code, 502)
        self.assertIn("error", resp.json())
