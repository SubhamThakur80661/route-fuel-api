"""
Django settings for the Route Fuel API (Spotter take-home assessment).

Kept intentionally small: SQLite for the station catalogue, DRF for the API,
and Django's local-memory cache for route/geocode response caching.
"""
import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

DEBUG = os.environ.get("DEBUG", "").lower() in ("1", "true", "yes")
# The test runner must work on a fresh clone with no env setup
# (`python manage.py test`); tests never serve traffic, so a
# throwaway key is safe there. Production stays fail-closed.
RUNNING_TESTS = len(sys.argv) > 1 and sys.argv[1] == "test"

SECRET_KEY = os.environ.get("SECRET_KEY", "")
if not SECRET_KEY:
    if DEBUG or RUNNING_TESTS:
        # Local development / tests only; never used in production.
        SECRET_KEY = "dev-only-route-fuel-api-key"
    else:
        from django.core.exceptions import ImproperlyConfigured

        raise ImproperlyConfigured(
            "SECRET_KEY environment variable is required when DEBUG is off."
        )
ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get(
        "ALLOWED_HOSTS", "localhost,127.0.0.1,.onrender.com"
    ).split(",")
    if h.strip()
]

REST_FRAMEWORK = {
    "EXCEPTION_HANDLER": "fuelroute.exceptions.custom_exception_handler",
    # Default-closed: any future endpoint requires authentication unless
    # it explicitly opts into AllowAny (the two public views below do).
    # There are no station write endpoints; the catalogue is loaded
    # offline by the load_stations command only.
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    # Anonymous throttling: a generous global anon cap, plus a tighter
    # scoped cap on the route-planning endpoint (it fans out to the
    # public OSRM/Nominatim services). Health is exempt (see views).
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": "120/min",
        "route_plan": "30/min",
        "geocode_suggest": "60/min",
    },
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "simple": {"format": "%(asctime)s %(levelname)s %(name)s: %(message)s"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "simple"},
    },
    "loggers": {
        "fuelroute": {
            "handlers": ["console"],
            "level": os.environ.get("LOG_LEVEL", "INFO"),
            "propagate": False,
        },
    },
}

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "rest_framework",
    "fuelroute",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.gzip.GZipMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

if not DEBUG:
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "same-origin"
    X_FRAME_OPTIONS = "DENY"

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {"context_processors": []},
    }
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}

# Local-memory cache: route responses + place-name geocodes.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "TIMEOUT": 60 * 60 * 24,  # 24h; road networks change slowly
    }
}

USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Route Fuel API settings -------------------------------------------------
# Free, keyless public services (see README for fair-use notes).
# Routing: OSRM first, Valhalla fallback. Geocoding: Nominatim
# first, then the local place index, then Photon.
OSRM_BASE_URL = "https://router.project-osrm.org"
VALHALLA_BASE_URL = "https://valhalla1.openstreetmap.de"
NOMINATIM_BASE_URL = "https://nominatim.openstreetmap.org"
PHOTON_BASE_URL = "https://photon.komoot.io"
# Re-measure recommended stops' detours on the road network after
# optimisation (one cached lookup per chosen stop). Tests disable
# this to stay offline; production keeps it on.
REAL_DETOURS_ENABLED = True
HTTP_USER_AGENT = "route-fuel-api/1.0 (Spotter take-home assessment)"

# Vehicle defaults from the assignment.
DEFAULT_RANGE_MILES = 500.0   # max miles on a full tank
DEFAULT_MPG = 10.0            # miles per gallon
DEFAULT_CORRIDOR_MILES = 5.0  # max one-way straight-line distance to a station

# Bundled data files.
DATA_DIR = BASE_DIR / "data"
FUEL_PRICES_CSV = DATA_DIR / "fuel-prices-for-be-assessment.csv"
CITY_CENTROIDS_JSON = DATA_DIR / "city_centroids.json"
GEOCODE_CACHE_JSON = DATA_DIR / "geocode_cache.json"
