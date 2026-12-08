"""Shared upstream HTTP helpers: error type + one-retry policy.

UpstreamError means the third-party service (Nominatim/OSRM/Photon/
Valhalla) is unavailable or returned a malformed payload — the API
maps it to HTTP 502. Domain outcomes (place not found, no route) use
their own exception types and map to 400/422.

Callers layer provider fallbacks on top: routing tries OSRM then
Valhalla, geocoding tries the local index, then Nominatim, then
Photon. This module only owns the per-request retry policy.
"""
import logging
import time

import requests

logger = logging.getLogger(__name__)


class UpstreamError(Exception):
    """Upstream service unavailable or malformed response (HTTP 502)."""


def _request_json(method, url, *, params=None, payload=None, headers=None,
                  timeout=15, throttle=None, service="upstream",
                  on_attempt=None):
    """HTTP JSON request with one retry (backoff) on 429/5xx or
    connection errors.

    ``throttle`` is an optional zero-arg callable invoked before every
    attempt (e.g. Nominatim's 1 req/s limiter). ``on_attempt`` is an
    optional zero-arg callable invoked once per actual HTTP attempt
    (external-call accounting). Returns (status, payload) for
    non-retryable HTTP statuses so callers can interpret domain
    payloads (e.g. OSRM's NoRoute, Valhalla's no-path 400); raises
    UpstreamError when the service is unreachable after the retry or
    the body is not JSON.
    """
    last_exc = None
    for attempt in (0, 1):
        if throttle is not None:
            throttle()
        if on_attempt is not None:
            on_attempt()
        try:
            if method == "POST":
                resp = requests.post(url, json=payload, headers=headers,
                                     timeout=timeout)
            else:
                resp = requests.get(url, params=params, headers=headers,
                                    timeout=timeout)
        except requests.RequestException as exc:
            last_exc = exc
            logger.warning("%s request failed (attempt %d): %s",
                           service, attempt + 1, exc)
            if attempt == 0:
                time.sleep(0.5)
                continue
            raise UpstreamError(f"{service} service unavailable: {exc}") from exc
        if resp.status_code == 429 or resp.status_code >= 500:
            logger.warning("%s returned HTTP %d (attempt %d)",
                           service, resp.status_code, attempt + 1)
            if attempt == 0:
                time.sleep(0.5)
                continue
            raise UpstreamError(
                f"{service} service unavailable: HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError as exc:
            logger.warning("%s returned malformed JSON: %s", service, exc)
            raise UpstreamError(
                f"{service} service returned a malformed response.") from exc
        return resp.status_code, body
    raise UpstreamError(f"{service} service unavailable: {last_exc}")


def get_json(url, *, params=None, headers=None, timeout=15, throttle=None,
             service="upstream", on_attempt=None):
    """GET JSON; see _request_json for the retry/error contract."""
    return _request_json("GET", url, params=params, headers=headers,
                         timeout=timeout, throttle=throttle,
                         service=service, on_attempt=on_attempt)


def post_json(url, *, payload=None, headers=None, timeout=30,
              service="upstream", on_attempt=None):
    """POST a JSON body and parse the JSON reply; see _request_json."""
    return _request_json("POST", url, payload=payload, headers=headers,
                         timeout=timeout, service=service,
                         on_attempt=on_attempt)
