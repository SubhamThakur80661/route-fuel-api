"""Shared upstream HTTP helpers: error type + one-retry policy.

UpstreamError means the third-party service (Nominatim/OSRM) is
unavailable or returned a malformed payload — the API maps it to
HTTP 502. Domain outcomes (place not found, no route) use their own
exception types and map to 400/422.
"""
import logging
import time

import requests

logger = logging.getLogger(__name__)


class UpstreamError(Exception):
    """Upstream service unavailable or malformed response (HTTP 502)."""


def get_json(url, *, params=None, headers=None, timeout=15, throttle=None,
             service="upstream"):
    """GET JSON with one retry (backoff) on 429/5xx or connection errors.

    ``throttle`` is an optional zero-arg callable invoked before every
    attempt (e.g. Nominatim's 1 req/s limiter). Returns (status, payload)
    for non-retryable HTTP statuses so callers can interpret domain
    payloads (e.g. OSRM's NoRoute); raises UpstreamError when the
    service is unreachable after the retry or the body is not JSON.
    """
    last_exc = None
    for attempt in (0, 1):
        if throttle is not None:
            throttle()
        try:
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
            payload = resp.json()
        except ValueError as exc:
            logger.warning("%s returned malformed JSON: %s", service, exc)
            raise UpstreamError(
                f"{service} service returned a malformed response.") from exc
        return resp.status_code, payload
    raise UpstreamError(f"{service} service unavailable: {last_exc}")
