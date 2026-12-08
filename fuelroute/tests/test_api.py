"""API tests with OSRM/Nominatim mocked out (no network in tests)."""
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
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


def fake_routes(start, finish):
    polyline = RoutePolyline(ROUTE_COORDS, total_miles=900.0)
    geojson = {
        "type": "LineString",
        "coordinates": [[lng, lat] for lat, lng in ROUTE_COORDS],
    }
    return [(polyline, geojson, 900.0, 13 * 3600, FAKE_STEPS)]


def fake_short_routes(start, finish):
    # 300-mile route: inside the default 500-mile tank range.
    coords = ROUTE_COORDS[:11]
    polyline = RoutePolyline(coords, total_miles=300.0)
    geojson = {
        "type": "LineString",
        "coordinates": [[lng, lat] for lat, lng in coords],
    }
    return [(polyline, geojson, 300.0, 5 * 3600, FAKE_STEPS)]


def fake_geocode(text):
    table = {
        "Start City": (35.0, -100.0, "Start City, USA"),
        "Finish City": (35.0, -84.5, "Finish City, USA"),
    }
    return table[text]


@override_settings(REAL_DETOURS_ENABLED=False)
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
    @patch("fuelroute.services.planner.get_routes", side_effect=fake_routes)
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
    @patch("fuelroute.services.planner.get_routes", side_effect=fake_routes)
    def test_infeasible_returns_422_with_segment(self, _route, _geo):
        Station.objects.all().delete()
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "Start City", "finish": "Finish City"},
            format="json",
        )
        self.assertEqual(resp.status_code, 422)
        self.assertIn("uncovered_segment_miles", resp.json()["error"]["detail"])

    def test_validation_error(self):
        resp = self.client.post("/api/route-fuel/", {"start": "X"}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("error", resp.json())

    @patch("fuelroute.services.planner.geocode_place", side_effect=fake_geocode)
    @patch("fuelroute.services.planner.get_routes", side_effect=fake_routes)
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
             patch("fuelroute.services.planner.get_routes",
                   side_effect=fake_routes):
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
    @patch("fuelroute.services.planner.get_routes", side_effect=fake_short_routes)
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
    @patch("fuelroute.services.planner.get_routes", side_effect=fake_routes)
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
        self.assertIn("outside the USA", resp.json()["error"]["message"])
        self.assertEqual(resp.json()["error"]["code"], "outside_usa")

    def test_same_start_and_finish_return_400(self):
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "35.0,-100.0", "finish": "35.0,-100.0"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"]["message"],
                         "Start and finish are the same location.")

    def test_start_finish_within_a_mile_return_400(self):
        # ~0.07 miles apart: still the same location for trip purposes.
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "35.0,-100.0", "finish": "35.001,-100.0"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"]["message"],
                         "Start and finish are the same location.")

    @patch("fuelroute.services.planner.get_routes", side_effect=fake_routes)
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
    @patch("fuelroute.services.planner.get_routes", side_effect=fake_routes)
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
            "OPIS snapshot dataset — fuel type & observation date not "
            "specified in source; demo prices, not live (treated as "
            "USD/gallon)")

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
    @patch("fuelroute.services.planner.get_routes",
           side_effect=UpstreamError("Routing service unavailable: boom"))
    def test_upstream_routing_error_returns_502(self, _route, _geo):
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "Start City", "finish": "Finish City"},
            format="json",
        )
        self.assertEqual(resp.status_code, 502)
        self.assertIn("error", resp.json())


@override_settings(REAL_DETOURS_ENABLED=False)
class PartialStartReserveApiTests(TestCase):
    """initial_fuel_fraction / arrival_reserve_gallons / precision /
    throttling behaviour, on the same mocked 900/300-mile routes."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.client = APIClient()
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

    def _post(self, body, route=fake_routes):
        with patch("fuelroute.services.planner.geocode_place",
                   side_effect=fake_geocode), \
             patch("fuelroute.services.planner.get_routes",
                   side_effect=route):
            return self.client.post("/api/route-fuel/", body, format="json")

    def test_stop_payload_exposes_coordinate_precision(self):
        resp = self._post({"start": "Start City", "finish": "Finish City"})
        self.assertEqual(resp.status_code, 200)
        stop = resp.json()["fuel_stops"][0]
        self.assertEqual(stop["coordinate_precision"], "poi")
        # A cheaper city-centroid station wins the plan and is labelled
        # as approximate. Clear the plan cache first: the catalogue
        # changed, so the cached plan from the first request is stale.
        from django.core.cache import cache
        Station.objects.create(
            opis_id="3", name="Centroid Stop", city="Near Midway",
            state="OK", price=Decimal("2.9000"), latitude=35.0,
            longitude=-92.0, geocode_precision=Station.PRECISION_CITY,
        )
        cache.clear()
        resp = self._post({"start": "Start City", "finish": "Finish City"})
        self.assertEqual(resp.status_code, 200)
        stop = resp.json()["fuel_stops"][0]
        self.assertEqual(stop["name"], "Centroid Stop")
        self.assertEqual(stop["coordinate_precision"], "city_centroid")

    def test_duration_minutes_and_fuel_after_refuelling(self):
        resp = self._post({"start": "Start City", "finish": "Finish City"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        # Additive duration field agrees with duration_hours.
        self.assertIn("duration_minutes", data["route"])
        self.assertAlmostEqual(
            data["route"]["duration_minutes"],
            data["route"]["duration_hours"] * 60, delta=1.0)
        # Fuel after refuelling = arrival + purchase, never above tank.
        tank = data["parameters"]["tank_gallons"]
        self.assertTrue(data["fuel_stops"])
        for stop in data["fuel_stops"]:
            self.assertIn("fuel_after_refuelling_gallons", stop)
            self.assertAlmostEqual(
                stop["fuel_after_refuelling_gallons"],
                min(tank, stop["fuel_on_arrival_gallons"]
                    + stop["gallons_bought"]), delta=0.02)
            self.assertLessEqual(
                stop["fuel_after_refuelling_gallons"], tank + 0.01)

    def test_partial_start_changes_plan_and_echoes_parameters(self):
        Station.objects.create(
            opis_id="4", name="Halfway", city="Halfway", state="OK",
            price=Decimal("3.0000"), latitude=35.0, longitude=-97.5,
            geocode_precision=Station.PRECISION_CITY,
        )
        # 300-mi route: full tank needs no stop; 40% (20 gal) does.
        full = self._post({"start": "Start City", "finish": "Finish City"},
                          route=fake_short_routes)
        self.assertEqual(full.json()["totals"]["stops"], 0)
        resp = self._post(
            {"start": "Start City", "finish": "Finish City",
             "initial_fuel_fraction": 0.4},
            route=fake_short_routes)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["totals"]["stops"], 1)
        params = data["parameters"]
        self.assertEqual(params["initial_fuel_fraction"], 0.4)
        self.assertAlmostEqual(params["initial_fuel_gallons"], 20.0)
        self.assertIn("40%", params["assumption"])
        reconciled = (params["initial_fuel_gallons"]
                      + data["totals"]["gallons_purchased"]
                      - data["totals"]["gallons_consumed"])
        self.assertAlmostEqual(
            reconciled,
            data["totals"]["fuel_remaining_on_arrival_gallons"], delta=0.05)

    def test_zero_start_without_start_station_returns_422(self):
        Station.objects.create(
            opis_id="4", name="Halfway", city="Halfway", state="OK",
            price=Decimal("3.0000"), latitude=35.0, longitude=-97.5,
            geocode_precision=Station.PRECISION_CITY,
        )
        resp = self._post(
            {"start": "Start City", "finish": "Finish City",
             "initial_fuel_fraction": 0.0},
            route=fake_short_routes)
        self.assertEqual(resp.status_code, 422)
        self.assertIn("no fuel", resp.json()["error"]["message"])

    def test_zero_start_with_station_at_origin_works(self):
        Station.objects.create(
            opis_id="5", name="Origin Fuel", city="Start City", state="OK",
            price=Decimal("3.0000"), latitude=35.0, longitude=-100.0,
            geocode_precision=Station.PRECISION_NOMINATIM,
        )
        Station.objects.create(
            opis_id="4", name="Halfway", city="Halfway", state="OK",
            price=Decimal("4.0000"), latitude=35.0, longitude=-97.5,
            geocode_precision=Station.PRECISION_CITY,
        )
        resp = self._post(
            {"start": "Start City", "finish": "Finish City",
             "initial_fuel_fraction": 0.0},
            route=fake_short_routes)
        self.assertEqual(resp.status_code, 200)
        totals = resp.json()["totals"]
        # Cheapest fuel is at the origin: buy all 30 gal there.
        self.assertEqual(totals["stops"], 1)
        self.assertAlmostEqual(totals["fuel_cost_usd"], 90.0, delta=1.0)

    def test_arrival_reserve_is_respected(self):
        Station.objects.create(
            opis_id="4", name="Halfway", city="Halfway", state="OK",
            price=Decimal("3.0000"), latitude=35.0, longitude=-97.5,
            geocode_precision=Station.PRECISION_CITY,
        )
        # No-stop arrival would be 20 gal; a 25-gal reserve forces a
        # 5-gal purchase at Halfway.
        resp = self._post(
            {"start": "Start City", "finish": "Finish City",
             "arrival_reserve_gallons": 25},
            route=fake_short_routes)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["totals"]["stops"], 1)
        self.assertGreaterEqual(
            data["totals"]["fuel_remaining_on_arrival_gallons"], 25.0 - 1e-9)
        self.assertEqual(data["parameters"]["arrival_reserve_gallons"], 25)

    def test_new_parameter_validation(self):
        for body in (
            {"start": "Start City", "finish": "Finish City",
             "initial_fuel_fraction": 1.5},
            {"start": "Start City", "finish": "Finish City",
             "initial_fuel_fraction": -0.1},
            {"start": "Start City", "finish": "Finish City",
             "arrival_reserve_gallons": -1},
            # 60 gal reserve exceeds the 50-gal default tank.
            {"start": "Start City", "finish": "Finish City",
             "arrival_reserve_gallons": 60},
        ):
            resp = self.client.post("/api/route-fuel/", body, format="json")
            self.assertEqual(resp.status_code, 400, body)

    def test_throttling_and_permission_configuration(self):
        from django.conf import settings
        from django.urls import resolve
        from rest_framework.permissions import AllowAny

        from fuelroute.views import RoutePlanThrottle

        rf = settings.REST_FRAMEWORK
        self.assertEqual(rf["DEFAULT_THROTTLE_RATES"]["route_plan"], "30/min")
        self.assertEqual(
            rf["DEFAULT_PERMISSION_CLASSES"],
            ["rest_framework.permissions.IsAuthenticated"])
        route_cls = resolve("/api/route-fuel/").func.cls
        self.assertEqual(route_cls.throttle_classes, [RoutePlanThrottle])
        self.assertEqual(route_cls.permission_classes, [AllowAny])
        health_cls = resolve("/api/health/").func.cls
        self.assertEqual(health_cls.throttle_classes, [])
        self.assertEqual(health_cls.permission_classes, [AllowAny])


def fake_two_routes(start, finish):
    """Two alternatives: slow/cheap-fuel vs fast (same endpoints)."""
    polyline = RoutePolyline(ROUTE_COORDS, total_miles=900.0)
    geojson = {
        "type": "LineString",
        "coordinates": [[lng, lat] for lat, lng in ROUTE_COORDS],
    }
    # Alternative 1 is shorter (850 mi) and faster (10 h) but its
    # stations sit at the same places; fuel cost differs by distance.
    fast_polyline = RoutePolyline(ROUTE_COORDS, total_miles=850.0)
    return [
        (polyline, geojson, 900.0, 13 * 3600, FAKE_STEPS),
        (fast_polyline, geojson, 850.0, 10 * 3600, FAKE_STEPS),
    ]


@override_settings(REAL_DETOURS_ENABLED=False)
class AuditFixApiTests(TestCase):
    """P0 audit fixes: labels, US validation, alternatives, marginals."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.client = APIClient()
        # Cheap at route mile ~450, pricey at ~300, mid at ~650.
        Station.objects.create(
            opis_id="1", name="Cheap Stop", city="Midway", state="OK",
            address="I-40 Exit 1", price=Decimal("3.0000"),
            price_observations=3, price_min=Decimal("2.9000"),
            price_max=Decimal("3.1000"),
            latitude=35.0, longitude=-92.25,
            geocode_precision=Station.PRECISION_NOMINATIM,
        )
        Station.objects.create(
            opis_id="2", name="Pricey Stop", city="Early", state="OK",
            price=Decimal("4.5000"), latitude=35.0, longitude=-94.83,
            geocode_precision=Station.PRECISION_CITY,
        )
        Station.objects.create(
            opis_id="3", name="Mid Stop", city="Late", state="OK",
            price=Decimal("3.5000"), latitude=35.0, longitude=-88.81,
            geocode_precision=Station.PRECISION_NOMINATIM,
        )

    def _post(self, body, route=fake_routes, geocode=fake_geocode):
        with patch("fuelroute.services.planner.geocode_place",
                   side_effect=geocode), \
             patch("fuelroute.services.planner.get_routes",
                   side_effect=route):
            return self.client.post("/api/route-fuel/", body, format="json")

    def test_labels_preserved_and_input_type(self):
        resp = self._post({
            "start": "35.0,-100.0", "finish": "35.0,-84.5",
            "start_label": "Oklahoma City, OK",
            "finish_label": "Nashville, TN",
        }, geocode=lambda t: {"35.0,-100.0": (35.0, -100.0, "35.0,-100.0"),
                              "35.0,-84.5": (35.0, -84.5, "35.0,-84.5")}[t])
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["start"]["query"], "Oklahoma City, OK")
        self.assertEqual(data["finish"]["query"], "Nashville, TN")
        self.assertEqual(data["start"]["input_type"], "coordinates")
        self.assertEqual(data["finish"]["input_type"], "coordinates")

    def test_place_input_type(self):
        resp = self._post({"start": "Start City", "finish": "Finish City"})
        data = resp.json()
        self.assertEqual(data["start"]["input_type"], "place")
        self.assertEqual(data["start"]["query"], "Start City")

    def test_toronto_mexico_city_vancouver_return_400(self):
        for coords in ("43.6532,-79.3832", "19.4326,-99.1332",
                       "49.2827,-123.1207"):
            resp = self.client.post(
                "/api/route-fuel/",
                {"start": coords, "finish": "35.0,-100.0"}, format="json")
            self.assertEqual(resp.status_code, 400, coords)
            self.assertEqual(resp.json()["error"]["code"], "outside_usa")

    def test_chicago_coordinates_accepted(self):
        resp = self._post(
            {"start": "41.8781,-87.6298", "finish": "35.0,-84.5"},
            geocode=lambda t: (41.8781, -87.6298, "Chicago")
            if t.startswith("41") else (35.0, -84.5, "Finish"))
        self.assertEqual(resp.status_code, 200)

    def test_honolulu_returns_422_coverage(self):
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "21.3099,-157.8581", "finish": "35.0,-100.0"},
            format="json")
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(resp.json()["error"]["code"], "outside_coverage")

    def test_savings_fields_and_aliases(self):
        resp = self._post({"start": "Start City", "finish": "Finish City"})
        totals = resp.json()["totals"]
        for key in ("en_route_spend_usd", "total_fuel_cost_usd",
                    "fillup_baseline_spend_usd",
                    "fillup_baseline_arrival_gallons",
                    "leftover_credit_usd", "baseline_leftover_credit_usd",
                    "savings_vs_fillup_usd", "savings_vs_fillup_pct",
                    "spend_saving_vs_fillup_usd",
                    "unit_price_usd_per_gallon"):
            self.assertIn(key, totals)
        self.assertEqual(totals["en_route_spend_usd"], totals["fuel_cost_usd"])
        self.assertEqual(totals["total_fuel_cost_usd"],
                         totals["consumption_cost_usd"])
        # Like-for-like identity: savings = baseline net - optimal net.
        baseline_net = (totals["fillup_baseline_spend_usd"]
                        - totals["baseline_leftover_credit_usd"])
        optimal_net = (totals["fuel_cost_usd"] - totals["leftover_credit_usd"])
        self.assertAlmostEqual(
            baseline_net - optimal_net, totals["savings_vs_fillup_usd"],
            delta=0.05)
        self.assertGreaterEqual(totals["savings_vs_fillup_usd"], -0.01)

    def test_stop_payload_new_fields_and_marginal(self):
        resp = self._post({"start": "Start City", "finish": "Finish City"})
        stop = resp.json()["fuel_stops"][0]
        self.assertEqual(stop["address"], "I-40 Exit 1")
        self.assertEqual(stop["price_observations"], 3)
        self.assertEqual(stop["price_min_usd"], 2.9)
        self.assertEqual(stop["price_max_usd"], 3.1)
        self.assertIn("route_point_latitude", stop)
        self.assertIn("route_point_longitude", stop)
        # The only reachable cheap stop: removing it forces the $4.50
        # station (or infeasibility) — marginal must be a number >= 0
        # or null with the plan still valid.
        self.assertIn("marginal_saving_usd", stop)
        if stop["marginal_saving_usd"] is not None:
            self.assertGreaterEqual(stop["marginal_saving_usd"], 0)

    def test_required_stop_marginal_is_null(self):
        Station.objects.filter(opis_id__in=["2", "3"]).delete()
        resp = self._post({"start": "Start City", "finish": "Finish City"})
        stop = resp.json()["fuel_stops"][0]
        # Without the single station the 900-mi trip is infeasible.
        self.assertIsNone(stop["marginal_saving_usd"])

    def test_exclude_station_ids_replans(self):
        resp = self._post({"start": "Start City", "finish": "Finish City",
                           "exclude_station_ids": ["1"]})
        self.assertEqual(resp.status_code, 200)
        ids = [s["opis_id"] for s in resp.json()["fuel_stops"]]
        self.assertNotIn("1", ids)
        self.assertEqual(
            resp.json()["parameters"]["excluded_station_ids"], ["1"])

    def test_alternatives_cheapest_selected_fastest_flagged(self):
        resp = self._post({"start": "Start City", "finish": "Finish City"},
                          route=fake_two_routes)
        data = resp.json()
        self.assertEqual(len(data["alternatives"]), 2)
        self.assertEqual(data["meta"]["alternatives_considered"], 2)
        fastest = [a for a in data["alternatives"] if a["is_fastest"]]
        cheapest = [a for a in data["alternatives"] if a["is_cheapest_fuel"]]
        self.assertEqual(len(fastest), 1)
        self.assertEqual(len(cheapest), 1)
        self.assertEqual(fastest[0]["duration_minutes"], 600.0)
        # Default selection is the cheapest-fuel alternative.
        self.assertEqual(data["selected_route_index"], cheapest[0]["index"])
        self.assertEqual(data["totals"]["fuel_cost_usd"],
                         cheapest[0]["en_route_spend_usd"])
        for alt in data["alternatives"]:
            self.assertIn("stop_count", alt)
            self.assertIn("distance_miles", alt)

    def test_route_index_selects_alternative(self):
        resp = self._post({"start": "Start City", "finish": "Finish City",
                           "route_index": 0}, route=fake_two_routes)
        data = resp.json()
        self.assertEqual(data["selected_route_index"], 0)
        self.assertEqual(data["route"]["distance_miles"], 900.0)

    def test_geometry_modes(self):
        full = self._post({"start": "Start City", "finish": "Finish City"})
        simp = self._post({"start": "Start City", "finish": "Finish City",
                           "geometry": "simplified"})
        none = self._post({"start": "Start City", "finish": "Finish City",
                           "geometry": "none"})
        full_coords = full.json()["route"]["geojson"]["geometry"]["coordinates"]
        simp_coords = simp.json()["route"]["geojson"]["geometry"]["coordinates"]
        self.assertLessEqual(len(simp_coords), len(full_coords))
        self.assertEqual(simp.json()["route"]["geometry_format"], "simplified")
        self.assertIsNone(none.json()["route"]["geojson"])
        self.assertEqual(none.json()["route"]["geometry_format"], "none")

    def test_min_stop_arrival_via_api(self):
        resp = self._post({"start": "Start City", "finish": "Finish City",
                           "min_stop_arrival_gallons": 2,
                           "min_purchase_gallons": 5,
                           "stop_penalty_usd": 3,
                           "arrival_reserve_gallons": 5})
        self.assertEqual(resp.status_code, 200)
        for stop in resp.json()["fuel_stops"]:
            self.assertGreaterEqual(stop["fuel_on_arrival_gallons"], 1.9)
            self.assertGreaterEqual(stop["gallons_bought"], 4.99)
        self.assertGreaterEqual(
            resp.json()["totals"]["fuel_remaining_on_arrival_gallons"], 4.99)

    def test_422_envelope_has_suggestion_and_geometry(self):
        Station.objects.all().delete()
        resp = self._post({"start": "Start City", "finish": "Finish City"})
        self.assertEqual(resp.status_code, 422)
        error = resp.json()["error"]
        self.assertEqual(error["code"], "infeasible_route")
        self.assertIn("No station is reachable between mile", error["message"])
        detail = error["detail"]
        self.assertIn("suggested_range_miles", detail)
        self.assertIn("route_geojson", detail)
        self.assertGreaterEqual(detail["suggested_range_miles"],
                                detail["gap_miles"])

    def test_validation_error_envelope_fields(self):
        resp = self.client.post(
            "/api/route-fuel/",
            {"start": "X", "finish": "Y", "min_stop_arrival_gallons": 999},
            format="json")
        self.assertEqual(resp.status_code, 400)
        error = resp.json()["error"]
        self.assertEqual(error["code"], "validation_error")
        self.assertIn("fields", error)


class GeocodeSuggestTests(TestCase):
    """Autocomplete: local US place index first, Nominatim fallback."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.client = APIClient()

    def _suggest(self, q):
        resp = self.client.get("/api/geocode-suggest/", {"q": q})
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def test_chic_ranks_chicago_first(self):
        data = self._suggest("chic")
        self.assertEqual(data[0]["name"], "Chicago")
        self.assertEqual(data[0]["state"], "IL")
        self.assertEqual(data[0]["label"], "Chicago, IL")

    def test_dalla_ranks_dallas_tx_first(self):
        data = self._suggest("dalla")
        self.assertEqual((data[0]["name"], data[0]["state"]), ("Dallas", "TX"))

    def test_new_y_ranks_new_york_first(self):
        data = self._suggest("new y")
        self.assertEqual((data[0]["name"], data[0]["state"]), ("New York", "NY"))

    def test_seatt_ranks_seattle_first(self):
        data = self._suggest("seatt")
        self.assertEqual((data[0]["name"], data[0]["state"]), ("Seattle", "WA"))

    def test_springf_returns_multiple_springfields_with_states(self):
        data = self._suggest("springf")
        springfields = [d for d in data if d["name"] == "Springfield"]
        self.assertGreaterEqual(len(springfields), 3)
        states = {d["state"] for d in springfields}
        self.assertTrue({"MO", "MA", "IL"} <= states)
        # Ranked by population: Missouri Springfield first.
        self.assertEqual(springfields[0]["state"], "MO")

    def test_suggestion_shape(self):
        data = self._suggest("dalla")
        self.assertEqual(
            set(data[0].keys()), {"name", "state", "label", "lat", "lng", "type"})

    def test_local_hits_skip_upstream(self):
        with patch("fuelroute.services.geocoding.get_json") as mock_get:
            self._suggest("chic")
        mock_get.assert_not_called()

    def test_fallback_merges_nominatim_when_few_local_hits(self):
        def fake_get_json(url, params=None, headers=None, timeout=None,
                          throttle=None, service=None):
            return 200, [
                {"display_name": "Zzxville, Some County, Texas, United States",
                 "lat": "31.0", "lon": "-98.0",
                 "address": {"state": "Texas"}},
                {"display_name": "Toronto, Ontario, Canada",
                 "lat": "43.65", "lon": "-79.38",
                 "address": {"state": "Ontario"}},
                {"display_name": "malformed entry without coordinates"},
            ]
        with patch("fuelroute.services.geocoding.get_json",
                   side_effect=fake_get_json) as mock_get:
            data = self._suggest("zzxv")
        mock_get.assert_called_once()
        labels = [d["label"] for d in data]
        self.assertIn("Zzxville, TX", labels)
        # Non-US fallback results are filtered by the boundary check.
        self.assertFalse(any("Toronto" in label for label in labels))

    def test_short_query_returns_empty_without_upstream_call(self):
        with patch("fuelroute.services.geocoding.get_json") as mock_get:
            resp = self.client.get("/api/geocode-suggest/", {"q": "da"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), [])
            resp = self.client.get("/api/geocode-suggest/")
            self.assertEqual(resp.json(), [])
        mock_get.assert_not_called()

    def test_suggest_results_are_cached(self):
        # "zzxv" has no local hits, so the fallback runs once and the
        # merged result is cached for the case-insensitive repeat.
        def fake_get_json(url, params=None, headers=None, timeout=None,
                          throttle=None, service=None):
            return 200, []
        with patch("fuelroute.services.geocoding.get_json",
                   side_effect=fake_get_json) as mock_get:
            first = self.client.get("/api/geocode-suggest/", {"q": "zzxv"})
            second = self.client.get("/api/geocode-suggest/", {"q": "Zzxv"})
        self.assertEqual(first.json(), second.json())
        self.assertEqual(mock_get.call_count, 1)

    def test_suggest_upstream_failure_returns_502(self):
        with patch("fuelroute.services.geocoding.get_json",
                   side_effect=UpstreamError("Geocoding service unavailable")):
            resp = self.client.get("/api/geocode-suggest/", {"q": "zzxv"})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json()["error"]["code"], "upstream_unavailable")

    def test_suggest_endpoint_is_throttled(self):
        from django.conf import settings
        from django.urls import resolve

        from fuelroute.views import GeocodeSuggestThrottle

        self.assertEqual(
            settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["geocode_suggest"],
            "60/min")
        cls = resolve("/api/geocode-suggest/").func.cls
        self.assertEqual(cls.throttle_classes, [GeocodeSuggestThrottle])


@override_settings(REAL_DETOURS_ENABLED=False)
class StrategyApiTests(TestCase):
    """Strategies, distance reconciliation, tank mode, warnings."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.client = APIClient()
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

    def _post(self, body):
        with patch("fuelroute.services.planner.geocode_place",
                   side_effect=fake_geocode), \
             patch("fuelroute.services.planner.get_routes",
                   side_effect=fake_routes):
            return self.client.post("/api/route-fuel/", body, format="json")

    def test_distance_reconciliation_and_legs(self):
        resp = self._post({"start": "Start City", "finish": "Finish City"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        t = data["totals"]
        self.assertAlmostEqual(t["base_route_miles"], 900.0, delta=0.2)
        self.assertAlmostEqual(
            t["base_route_miles"] + t["detour_miles_total"],
            t["planned_miles"], delta=0.11)
        self.assertAlmostEqual(t["planned_miles"],
                               t["miles_driven_incl_detours"], delta=0.11)
        legs = data["legs"]
        self.assertEqual(len(legs), len(data["fuel_stops"]) + 1)
        self.assertAlmostEqual(
            sum(l["planned_miles"] for l in legs), t["planned_miles"],
            delta=0.11)
        self.assertEqual(data["alternatives"][0]["legs"], legs)

    def test_strategy_comparison_block(self):
        resp = self._post({"start": "Start City", "finish": "Finish City"})
        data = resp.json()
        self.assertEqual(data["strategy"], "cheapest")
        comp = data["strategy_comparison"]
        self.assertEqual(set(comp), {"cheapest", "fewest_stops", "balanced"})
        for entry in comp.values():
            self.assertTrue(entry["feasible"])
            self.assertIn("planned_miles", entry)
            self.assertIn("arrival_fuel_gallons", entry)
        self.assertLessEqual(comp["fewest_stops"]["stops"],
                             comp["cheapest"]["stops"])
        self.assertLessEqual(comp["cheapest"]["en_route_spend_usd"],
                             comp["fewest_stops"]["en_route_spend_usd"] + 0.01)

    def test_fewest_stops_strategy_echo(self):
        resp = self._post({"start": "Start City", "finish": "Finish City",
                           "strategy": "fewest_stops"})
        data = resp.json()
        self.assertEqual(data["strategy"], "fewest_stops")
        self.assertEqual(data["parameters"]["strategy"], "fewest_stops")
        self.assertEqual(
            data["parameters"]["strategy_params"]["stop_penalty_usd"],
            "lexicographic")

    def test_balanced_reserve_and_params(self):
        resp = self._post({"start": "Start City", "finish": "Finish City",
                           "strategy": "balanced"})
        data = resp.json()
        sp = data["parameters"]["strategy_params"]
        self.assertEqual(sp["arrival_reserve_gallons"], 5.0)
        self.assertEqual(sp["min_purchase_gallons"], 3.0)
        self.assertEqual(sp["stop_penalty_usd"], 8.0)
        self.assertEqual(sp["detour_penalty_usd_per_mile"], 1.0)
        self.assertGreaterEqual(
            data["totals"]["fuel_remaining_on_arrival_gallons"], 4.99)
        for s in data["fuel_stops"]:
            self.assertGreaterEqual(s["gallons_bought"], 2.99)
            self.assertGreaterEqual(s["fuel_on_arrival_gallons"], 1.99)

    def test_arrival_reserve_pct(self):
        # 10% of the 50-gal tank = 5 gal reserve (the route's last
        # stop caps arrival at 5 gal, so higher pcts are infeasible).
        resp = self._post({"start": "Start City", "finish": "Finish City",
                           "arrival_reserve_pct": 10})
        data = resp.json()
        self.assertEqual(
            data["parameters"]["strategy_params"]
            ["arrival_reserve_gallons"], 5.0)
        self.assertGreaterEqual(
            data["totals"]["fuel_remaining_on_arrival_gallons"], 4.99)

    def test_invalid_strategy_rejected(self):
        resp = self._post({"start": "Start City", "finish": "Finish City",
                           "strategy": "fastest"})
        self.assertEqual(resp.status_code, 400)

    def test_tank_input_mode(self):
        resp = self._post({"start": "Start City", "finish": "Finish City",
                           "tank_gallons": 50, "starting_fuel_pct": 100})
        self.assertEqual(resp.status_code, 200)
        params = resp.json()["parameters"]
        self.assertEqual(params["tank_input_mode"], "tank")
        self.assertEqual(params["range_miles"], 500.0)
        self.assertEqual(params["tank_gallons"], 50.0)
        self.assertEqual(params["initial_fuel_gallons"], 50.0)

    def test_tank_mode_derived_range_validation(self):
        resp = self._post({"start": "Start City", "finish": "Finish City",
                           "tank_gallons": 2, "mpg": 3})
        self.assertEqual(resp.status_code, 400)

    def test_starting_fuel_pct_overrides_fraction(self):
        resp = self._post({"start": "Start City", "finish": "Finish City",
                           "starting_fuel_pct": 50})
        # 25 gal cannot reach the first station (~300 mi): 422.
        self.assertEqual(resp.status_code, 422)

    def test_tight_leg_warning(self):
        Station.objects.all().delete()
        # Station at route mile ~480 of 900 (96% of the 500-mi range).
        Station.objects.create(
            opis_id="9", name="Far Stop", city="Far", state="OK",
            price=Decimal("3.0000"), latitude=35.0, longitude=-91.73,
            geocode_precision=Station.PRECISION_NOMINATIM,
        )
        resp = self._post({"start": "Start City", "finish": "Finish City"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        codes = [w["code"] for w in data["warnings"]]
        self.assertIn("tight_leg", codes)
        self.assertTrue(data["fuel_stops"][0]["tight_leg_in"])
        self.assertTrue(data["legs"][0]["tight"])

    def test_stop_payload_honesty_fields(self):
        resp = self._post({"start": "Start City", "finish": "Finish City"})
        stop = resp.json()["fuel_stops"][0]
        self.assertEqual(stop["coordinate_confidence"], "Verified POI")
        self.assertEqual(stop["detour_source"], "estimate")
        self.assertIn("detour_display", stop)


class RealDetourApiTests(TestCase):
    """Road-network detour re-measurement + feasibility fallback."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.client = APIClient()
        Station.objects.create(
            opis_id="1", name="Cheap Stop", city="Midway", state="OK",
            price=Decimal("3.0000"), latitude=35.0, longitude=-92.25,
            geocode_precision=Station.PRECISION_NOMINATIM,
        )

    def _post(self, detour_side_effect, extra=None):
        body = {"start": "Start City", "finish": "Finish City"}
        body.update(extra or {})
        with patch("fuelroute.services.planner.geocode_place",
                   side_effect=fake_geocode), \
             patch("fuelroute.services.planner.get_routes",
                   side_effect=fake_routes), \
             patch("fuelroute.services.planner.road_detour_miles",
                   side_effect=detour_side_effect):
            return self.client.post("/api/route-fuel/", body, format="json")

    def test_road_detour_applied(self):
        # min_purchase 45 rounds the 40-gal purchase up, leaving
        # slack that absorbs the 6-mile road detour: the plan stays
        # feasible, spend is unchanged, planned miles adopt the
        # road detour.
        resp = self._post(lambda rp, st: 6.0,
                          extra={"min_purchase_gallons": 45})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["detour_source"], "road_network")
        self.assertFalse(data["detour_fallback"])
        self.assertAlmostEqual(data["totals"]["detour_miles_total"], 6.0)
        self.assertAlmostEqual(data["totals"]["planned_miles"], 906.0)
        self.assertAlmostEqual(data["totals"]["en_route_spend_usd"], 135.0)
        self.assertEqual(data["fuel_stops"][0]["detour_source"],
                         "road_network")

    def test_infeasible_road_detour_falls_back(self):
        resp = self._post(lambda rp, st: 200.0)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["detour_source"], "estimate")
        self.assertTrue(data["detour_fallback"])
        self.assertIn("detour_estimate_fallback",
                      [w["code"] for w in data["warnings"]])
        self.assertAlmostEqual(data["totals"]["planned_miles"], 900.0,
                               delta=1.0)

    def test_unavailable_road_detour_falls_back(self):
        resp = self._post(lambda rp, st: None)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["detour_fallback"])
        self.assertEqual(data["detour_source"], "estimate")
