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
        mock_get.side_effect = requests.ConnectionError("down")
        with self.assertRaises(UpstreamError):
            geocode_place("Nowhere Town")
        self.assertEqual(mock_get.call_count, 2)  # one retry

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
        mock_get.return_value = fake_response(payload=[])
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

    @patch("fuelroute.services.upstream.requests.get")
    def test_no_route_is_routing_error_not_upstream(self, mock_get):
        mock_get.return_value = fake_response(
            status=400, payload={"code": "NoRoute", "routes": []})
        with self.assertRaises(RoutingError):
            get_route((35.0, -100.0), (35.0, -84.5))

    @patch("fuelroute.services.upstream.requests.get")
    def test_malformed_route_payload_becomes_upstream_error(self, mock_get):
        mock_get.return_value = fake_response(
            payload={"code": "Ok", "routes": [{"distance": 1000}]})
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

    @patch("fuelroute.services.upstream.requests.get")
    def test_persistent_503_becomes_upstream_error(self, mock_get):
        mock_get.return_value = fake_response(status=503)
        with self.assertRaises(UpstreamError):
            get_route((35.0, -100.0), (35.0, -84.5))
        self.assertEqual(mock_get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
