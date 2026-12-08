"""Upstream resilience tests: retry policy + error mapping (mocked HTTP)."""
import unittest
from unittest.mock import Mock, patch

import requests
from django.core.cache import cache
from django.test import TestCase

from fuelroute.services.geocoding import GeocodeError, geocode_place
from fuelroute.services.routing import RoutingError, get_route
from fuelroute.services.upstream import UpstreamError


def fake_response(status=200, payload=None, json_error=False):
    resp = Mock()
    resp.status_code = status
    if json_error:
        resp.json.side_effect = ValueError("not json")
    else:
        resp.json.return_value = payload
    return resp


class GeocodingUpstreamTests(TestCase):
    def setUp(self):
        cache.clear()

    @patch("fuelroute.services.upstream.requests.get")
    def test_connection_error_becomes_upstream_error(self, mock_get):
        # Nominatim down (2 attempts incl. retry) AND Photon down
        # (2 attempts) -> 502. Neither name local-matches.
        mock_get.side_effect = requests.ConnectionError("down")
        with self.assertRaises(UpstreamError):
            geocode_place("Nowhere Town")
        self.assertEqual(mock_get.call_count, 4)  # 2 per provider

    @patch("fuelroute.services.upstream.requests.get")
    def test_malformed_json_becomes_upstream_error(self, mock_get):
        mock_get.return_value = fake_response(json_error=True)
        with self.assertRaises(UpstreamError):
            geocode_place("Broken Town")

    @patch("fuelroute.services.upstream.requests.get")
    def test_malformed_result_becomes_upstream_error(self, mock_get):
        mock_get.return_value = fake_response(payload=[{"nope": 1}])
        with self.assertRaises(UpstreamError):
            geocode_place("Weird Town")

    @patch("fuelroute.services.upstream.requests.get")
    def test_empty_result_is_geocode_error_not_upstream(self, mock_get):
        # Nominatim finds nothing; Photon also finds nothing -> 400.
        def dispatch(url, **kwargs):
            if "photon" in url:
                return fake_response(payload={"type": "FeatureCollection",
                                              "features": []})
            return fake_response(payload=[])
        mock_get.side_effect = dispatch
        with self.assertRaises(GeocodeError):
            geocode_place("Missing Town")

    @patch("fuelroute.services.upstream.requests.get")
    def test_retries_once_on_500_then_succeeds(self, mock_get):
        mock_get.side_effect = [
            fake_response(status=500),
            fake_response(payload=[{"lat": "35.0", "lon": "-100.0",
                                    "display_name": "Retry Town, USA"}]),
        ]
        lat, lng, _name = geocode_place("Retry Town")
        self.assertEqual((lat, lng), (35.0, -100.0))
        self.assertEqual(mock_get.call_count, 2)


class RoutingUpstreamTests(TestCase):
    def setUp(self):
        cache.clear()

    @patch("fuelroute.services.upstream.requests.post")
    @patch("fuelroute.services.upstream.requests.get")
    def test_no_route_is_routing_error_not_upstream(self, mock_get, mock_post):
        # OSRM says NoRoute; Valhalla also finds no path (400) -> 422.
        mock_get.return_value = fake_response(
            status=400, payload={"code": "NoRoute", "routes": []})
        mock_post.return_value = fake_response(
            status=400, payload={"error_code": 442,
                                 "error": "No path could be found"})
        with self.assertRaises(RoutingError):
            get_route((35.0, -100.0), (35.0, -84.5))

    @patch("fuelroute.services.upstream.requests.post")
    @patch("fuelroute.services.upstream.requests.get")
    def test_malformed_route_payload_becomes_upstream_error(
            self, mock_get, mock_post):
        # OSRM malformed -> Valhalla tried; Valhalla also down -> 502.
        mock_get.return_value = fake_response(
            payload={"code": "Ok", "routes": [{"distance": 1000}]})
        mock_post.return_value = fake_response(status=503)
        with self.assertRaises(UpstreamError):
            get_route((35.0, -100.0), (35.0, -84.5))

    @patch("fuelroute.services.upstream.requests.get")
    def test_steps_parsed_into_instructions(self, mock_get):
        payload = {
            "code": "Ok",
            "routes": [{
                "distance": 1609344, "duration": 3600,
                "geometry": {"type": "LineString",
                             "coordinates": [[-100.0, 35.0], [-99.0, 35.0]]},
                "legs": [{"steps": [
                    {"maneuver": {"type": "depart", "modifier": "north",
                                  "location": [-100.0, 35.0]},
                     "name": "", "ref": "I 35 N", "distance": 160934},
                    {"maneuver": {"type": "continue", "modifier": "straight",
                                  "location": [-99.5, 35.0]},
                     "name": "", "ref": "I 35 N", "distance": 160934},
                    {"maneuver": {"type": "off ramp", "modifier": "slight right",
                                  "location": [-99.2, 35.0]},
                     "name": "", "ref": "", "exits": "12",
                     "destinations": "Springfield", "distance": 3219},
                    {"maneuver": {"type": "merge", "modifier": "slight left",
                                  "location": [-99.1, 35.0]},
                     "name": "", "ref": "I 55 N", "distance": 1448410},
                    {"maneuver": {"type": "arrive", "modifier": "",
                                  "location": [-99.0, 35.0]},
                     "name": "", "distance": 0},
                ]}],
            }],
        }
        mock_get.return_value = fake_response(payload=payload)
        _poly, _geo, dist, _dur, steps = get_route((35.0, -100.0), (35.0, -99.0))
        # steps=true must be requested
        params = mock_get.call_args.kwargs.get("params") or mock_get.call_args[1]["params"]
        self.assertEqual(params["steps"], "true")
        instructions = [st["instruction"] for st in steps]
        self.assertEqual(instructions[0], "Head north on I-35 N")
        # continue on same road merges into the depart step (100 + 100 mi)
        self.assertEqual(steps[0]["distance_miles"], 200.0)
        self.assertIn("Take exit 12 toward Springfield", instructions)
        self.assertIn("Merge onto I-55 N", instructions)
        self.assertEqual(instructions[-1], "Arrive at your destination")
        self.assertEqual(steps[0]["latitude"], 35.0)
        self.assertEqual(steps[0]["longitude"], -100.0)

    @patch("fuelroute.services.upstream.requests.post")
    @patch("fuelroute.services.upstream.requests.get")
    def test_persistent_503_becomes_upstream_error(self, mock_get, mock_post):
        # OSRM 503 (retried once) -> Valhalla 503 (retried once) -> 502.
        mock_get.return_value = fake_response(status=503)
        mock_post.return_value = fake_response(status=503)
        with self.assertRaises(UpstreamError):
            get_route((35.0, -100.0), (35.0, -84.5))
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(mock_post.call_count, 2)


def encode_polyline6(coords):
    """Test helper: encode (lat, lng) pairs as a Valhalla polyline6."""
    out = []
    prev_lat = prev_lng = 0
    for lat, lng in coords:
        for value, prev in ((round(lat * 1e6), prev_lat),
                            (round(lng * 1e6), prev_lng)):
            delta = value - prev
            delta = ~(delta << 1) if delta < 0 else (delta << 1)
            while delta >= 0x20:
                out.append(chr((0x20 | (delta & 0x1F)) + 63))
                delta >>= 5
            out.append(chr(delta + 63))
        prev_lat, prev_lng = round(lat * 1e6), round(lng * 1e6)
    return "".join(out)


def valhalla_payload():
    coords = [(35.0, -100.0), (35.0, -97.0), (35.0, -94.0),
              (35.0, -91.0), (35.0, -88.0), (35.0, -84.5)]
    trip = {
        "summary": {"length": 900.0, "time": 46800.0},
        "legs": [{
            "summary": {"length": 900.0, "time": 46800.0},
            "shape": encode_polyline6(coords),
            "maneuvers": [
                {"type": 1, "instruction": "Drive east.",
                 "street_names": ["I 40 East"], "length": 450.0,
                 "begin_shape_index": 0, "end_shape_index": 2},
                {"type": 20,
                 "instruction": "Take exit 12 onto I 55 North toward Chicago.",
                 "street_names": ["I 55 North"], "length": 449.9,
                 "begin_shape_index": 3, "end_shape_index": 4},
                {"type": 4, "instruction": "You have arrived at your destination.",
                 "length": 0.0, "begin_shape_index": 5,
                 "end_shape_index": 5},
            ],
        }],
    }
    return {"trip": trip, "alternates": []}


class ValhallaFallbackTests(TestCase):
    def setUp(self):
        cache.clear()

    @patch("fuelroute.services.upstream.requests.post")
    @patch("fuelroute.services.upstream.requests.get")
    def test_osrm_down_falls_back_to_valhalla(self, mock_get, mock_post):
        mock_get.return_value = fake_response(status=503)
        mock_post.return_value = fake_response(payload=valhalla_payload())
        _poly, geo, dist, dur, steps = get_route(
            (35.0, -100.0), (35.0, -92.0))
        self.assertEqual(dist, 900.0)
        self.assertEqual(dur, 46800.0)
        self.assertEqual(geo["coordinates"][0], [-100.0, 35.0])
        self.assertEqual(geo["coordinates"][-1], [-84.5, 35.0])
        # Valhalla request shape: auto costing, alternates, miles.
        body = mock_post.call_args.kwargs.get("json") or mock_post.call_args[1]["json"]
        self.assertEqual(body["costing"], "auto")
        self.assertEqual(body["alternates"], 2)
        self.assertEqual(body["directions_options"], {"units": "miles"})
        self.assertEqual(body["locations"][0], {"lat": 35.0, "lon": -100.0})
        # Steps mapped into the OSRM vocabulary; refs normalised.
        self.assertEqual(steps[0]["instruction"], "Drive east")
        self.assertEqual(steps[0]["road_name"], "I-40 East")
        self.assertEqual(steps[0]["maneuver_type"], "depart")
        self.assertEqual(steps[0]["latitude"], 35.0)
        self.assertEqual(steps[0]["longitude"], -100.0)
        self.assertIn("Take exit 12 onto I-55 North toward Chicago",
                      [s["instruction"] for s in steps])
        self.assertEqual(steps[-1]["instruction"],
                         "Arrive at your destination")
        # "via" derivation needs road distances: I-55 carries ~450 mi.
        by_road = {}
        for s in steps:
            if s["road_name"]:
                by_road[s["road_name"]] = (
                    by_road.get(s["road_name"], 0) + s["distance_miles"])
        self.assertAlmostEqual(by_road["I-55 North"], 449.9, delta=0.1)

    @patch("fuelroute.services.upstream.requests.post")
    @patch("fuelroute.services.upstream.requests.get")
    def test_osrm_success_never_calls_valhalla(self, mock_get, mock_post):
        mock_get.return_value = fake_response(payload={
            "code": "Ok",
            "routes": [{
                "distance": 1609344, "duration": 3600,
                "geometry": {"type": "LineString",
                             "coordinates": [[-100.0, 35.0], [-99.0, 35.0]]},
                "legs": [],
            }],
        })
        get_route((35.0, -100.0), (35.0, -99.0))
        mock_post.assert_not_called()

    @patch("fuelroute.services.upstream.requests.post")
    @patch("fuelroute.services.upstream.requests.get")
    def test_osrm_no_route_valhalla_succeeds(self, mock_get, mock_post):
        mock_get.return_value = fake_response(
            status=400, payload={"code": "NoRoute", "routes": []})
        mock_post.return_value = fake_response(payload=valhalla_payload())
        _poly, _geo, dist, _dur, _steps = get_route(
            (35.0, -100.0), (35.0, -92.0))
        self.assertEqual(dist, 900.0)

    @patch("fuelroute.services.upstream.requests.post")
    @patch("fuelroute.services.upstream.requests.get")
    def test_osrm_no_route_valhalla_down_stays_routing_error(
            self, mock_get, mock_post):
        mock_get.return_value = fake_response(
            status=400, payload={"code": "NoRoute", "routes": []})
        mock_post.return_value = fake_response(status=503)
        with self.assertRaises(RoutingError):
            get_route((35.0, -100.0), (35.0, -92.0))

    @patch("fuelroute.services.upstream.requests.post")
    @patch("fuelroute.services.upstream.requests.get")
    def test_valhalla_alternates_become_route_options(
            self, mock_get, mock_post):
        payload = valhalla_payload()
        alt = valhalla_payload()["trip"]
        alt["summary"] = {"length": 950.0, "time": 50000.0}
        payload["alternates"] = [{"trip": alt}]
        mock_get.return_value = fake_response(status=503)
        mock_post.return_value = fake_response(payload=payload)
        from fuelroute.services.routing import get_routes
        routes = get_routes((35.0, -100.0), (35.0, -92.0))
        self.assertEqual([r[2] for r in routes], [900.0, 950.0])

    @patch("fuelroute.services.upstream.requests.post")
    @patch("fuelroute.services.upstream.requests.get")
    def test_route_call_count_counts_actual_attempts(
            self, mock_get, mock_post):
        from fuelroute.services.routing import (
            reset_route_call_count, route_call_count)
        mock_get.return_value = fake_response(status=503)
        mock_post.return_value = fake_response(payload=valhalla_payload())
        reset_route_call_count()
        get_route((35.0, -100.0), (35.0, -92.0))
        # OSRM attempt + OSRM retry + Valhalla attempt.
        self.assertEqual(route_call_count(), 3)


    @patch("fuelroute.services.upstream.requests.post")
    @patch("fuelroute.services.upstream.requests.get")
    def test_long_trip_is_segmented_for_valhalla_cap(self, mock_get, mock_post):
        # Seattle -> Denver straight-line ~1020 mi exceeds Valhalla's
        # 1500 km cap, so the fallback must split at a catalogue city
        # and stitch the segment legs into one route option.
        mock_get.return_value = fake_response(status=503)
        segment_calls = []

        def segment_trip(body):
            a, b = body["locations"]
            segment_calls.append((a, b))
            coords = [(a["lat"], a["lon"]), (b["lat"], b["lon"])]
            return {"trip": {
                "summary": {"length": 650.0, "time": 36000.0},
                "legs": [{
                    "summary": {"length": 650.0, "time": 36000.0},
                    "shape": encode_polyline6(coords),
                    "maneuvers": [
                        {"type": 8, "instruction": "Continue on I 90 East.",
                         "street_names": ["I 90 East"], "length": 650.0,
                         "begin_shape_index": 0, "end_shape_index": 1},
                    ],
                }],
            }, "alternates": []}

        mock_post.side_effect = (
            lambda url, **kw: fake_response(payload=segment_trip(kw["json"])))
        from fuelroute.services.routing import get_routes
        routes = get_routes((47.6062, -122.3321), (39.7392, -104.9849))
        self.assertEqual(len(routes), 1)  # segmented: single option
        self.assertGreaterEqual(len(segment_calls), 2)
        # First segment starts at Seattle, last ends at Denver, and
        # consecutive segments share the waypoint.
        self.assertEqual(segment_calls[0][0]["lat"], 47.6062)
        self.assertEqual(segment_calls[-1][1]["lat"], 39.7392)
        for (_, b), (a2, _) in zip(segment_calls, segment_calls[1:]):
            self.assertEqual(b, a2)
        _poly, geo, dist, dur, steps = routes[0]
        self.assertEqual(dist, 650.0 * len(segment_calls))
        self.assertEqual(dur, 36000.0 * len(segment_calls))
        self.assertEqual(geo["coordinates"][0], [-122.3321, 47.6062])
        self.assertEqual(geo["coordinates"][-1], [-104.9849, 39.7392])
        self.assertTrue(all(s["road_name"] == "I-90 East" for s in steps))


class PhotonFallbackTests(TestCase):
    def setUp(self):
        cache.clear()

    @staticmethod
    def _dispatch(nominatim, photon):
        def dispatch(url, **kwargs):
            return photon if "photon" in url else nominatim
        return dispatch

    @patch("fuelroute.services.upstream.requests.get")
    def test_nominatim_down_falls_back_to_photon(self, mock_get):
        photon = fake_response(payload={
            "type": "FeatureCollection",
            "features": [{
                "geometry": {"coordinates": [-96.7968559, 32.7762719]},
                "properties": {"name": "Dallas", "state": "Texas",
                               "countrycode": "US"},
            }],
        })
        mock_get.side_effect = self._dispatch(
            fake_response(status=503), photon)
        lat, lng, name = geocode_place("Dallas County Seat")
        self.assertAlmostEqual(lat, 32.7762719)
        self.assertAlmostEqual(lng, -96.7968559)
        self.assertEqual(name, "Dallas, Texas, USA")

    @patch("fuelroute.services.upstream.requests.get")
    def test_local_exact_match_used_when_nominatim_down(self, mock_get):
        # Nominatim down -> offline exact match answers; Photon (which
        # would also answer) is never needed.
        seen_urls = []

        def dispatch(url, **kwargs):
            seen_urls.append(url)
            if "photon" in url:
                return fake_response(payload={
                    "type": "FeatureCollection", "features": []})
            return fake_response(status=503)
        mock_get.side_effect = dispatch
        lat, lng, name = geocode_place("Dallas, TX")
        self.assertEqual((lat, lng), (32.78, -96.8))
        self.assertEqual(name, "Dallas, TX, USA")
        self.assertFalse(any("photon" in u for u in seen_urls))

    @patch("fuelroute.services.upstream.requests.get")
    def test_nominatim_coordinates_stay_authoritative(self, mock_get):
        # Healthy Nominatim wins over the local index, so route
        # geometry/hero numbers are unchanged from pre-fallback code.
        mock_get.return_value = fake_response(payload=[{
            "lat": "32.7767", "lon": "-96.7970",
            "display_name": "Dallas, Texas, United States"}])
        lat, lng, _name = geocode_place("Dallas, TX")
        self.assertEqual((lat, lng), (32.7767, -96.7970))

    @patch("fuelroute.services.upstream.requests.get")
    def test_ambiguous_local_name_falls_through_to_nominatim(self, mock_get):
        # Bare "Springfield" exists in several states: local index must
        # not guess; Nominatim decides.
        mock_get.return_value = fake_response(payload=[{
            "lat": "37.2153", "lon": "-93.2982",
            "display_name": "Springfield, Missouri, United States"}])
        lat, lng, _name = geocode_place("Springfield")
        self.assertEqual((lat, lng), (37.2153, -93.2982))
        self.assertTrue(mock_get.called)

    @patch("fuelroute.services.upstream.requests.get")
    def test_photon_non_us_result_is_geocode_error(self, mock_get):
        photon = fake_response(payload={
            "type": "FeatureCollection",
            "features": [{
                "geometry": {"coordinates": [-79.3832, 43.6532]},
                "properties": {"name": "Toronto", "countrycode": "CA"},
            }],
        })
        mock_get.side_effect = self._dispatch(fake_response(payload=[]), photon)
        with self.assertRaises(GeocodeError):
            geocode_place("Toronto Town")


if __name__ == "__main__":
    unittest.main()
