# Route Fuel API

Minimum-cost fuel-stop planning for US driving routes. Given a start and a
finish location, the API finds the driving route, locates truck stops near
it from the supplied OPIS fuel-price dataset, and computes the cheapest set
of fuel stops for a vehicle with a 500-mile tank range at 10 mpg — returning
the route as GeoJSON (ready to draw on a map), the ordered stops with
purchase amounts, and the total fuel cost.

Built for the Spotter Backend (Django) Engineer assessment.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py load_stations     # loads + geocodes the station catalogue
python manage.py runserver
```

Then open the interactive demo at <http://127.0.0.1:8000/demo/> or call the
API directly:

```bash
curl -X POST http://127.0.0.1:8000/api/route-fuel/ \
  -H 'Content-Type: application/json' \
  -d '{"start": "Dallas, TX", "finish": "Chicago, IL"}'
```

A Postman collection is included (`postman_collection.json`). Sample
responses for five routes live in `samples/`.

## API

### `POST /api/route-fuel/`

| Field | Type | Default | Notes |
|---|---|---|---|
| `start` | string | — | Place name (`"Dallas, TX"`) or `"lat,lng"` |
| `finish` | string | — | Place name or `"lat,lng"` |
| `range_miles` | number | 500 | Miles per full tank |
| `mpg` | number | 10 | Fuel economy |
| `corridor_miles` | number | 5 | Max one-way detour from route to a station |

Response (abridged — full example in `samples/dallas-chicago.json`):

```json
{
  "start":  {"query": "Dallas, TX", "resolved": "Dallas, Dallas County, Texas, United States",
             "latitude": 32.7762719, "longitude": -96.7968559},
  "finish": {"query": "Chicago, IL", "resolved": "Chicago, Cook County, Illinois, United States",
             "latitude": 41.8755616, "longitude": -87.6244212},
  "parameters": {"range_miles": 500, "mpg": 10, "corridor_miles": 5, "tank_gallons": 50.0,
                 "assumption": "Vehicle starts with a full tank; total cost is money spent at en-route stops."},
  "route": {"distance_miles": 966.5, "duration_hours": 13.85,
            "geojson": {"type": "Feature", "geometry": {"type": "LineString", "coordinates": ["..."]}}},
  "fuel_stops": [
    {"name": "EXTRA MILE TRUCK STOP", "city": "Hooks", "state": "TX", "mile_marker": 162.8,
     "detour_miles_round_trip": 1.14, "price_per_gallon": 2.8173,
     "gallons_bought": 16.31, "cost_usd": 45.96}
  ],
  "totals": {"stops": 2, "miles_driven_incl_detours": 970.4, "gallons_purchased": 47.19,
             "gallons_consumed": 97.04, "fuel_cost_usd": 136.39},
  "meta": {"candidate_stations_considered": 158, "cache": "miss", "response_time_ms": 4380}
}
```

Errors are explicit: `400` for an unresolvable place, `422` for an
unroutable pair or a route segment with no station reachable within one
tank (the response names the uncovered mile segment).

### `GET /api/health/`

Returns `{"status": "ok", "stations_loaded": ..., "stations_geocoded": ...}`.

### `GET /demo/`

Leaflet map demo: enter start/finish, see the route and stops drawn, with
per-stop purchase details.

## How it works

```
start/finish text
  └─ Nominatim geocode (≤2 calls, cached 24h)
      └─ OSRM driving route (1 call, cached) ── polyline + distance
          └─ station candidates: grid index lookup + projection onto route
              └─ DP optimiser ── stops, purchases, total cost
```

**External calls per uncached request: at most 3** (2 geocodes + 1 route),
and zero on a cache hit. Everything else is local.

### Station data & geocoding (offline)

The supplied CSV has 8,151 rows with highway-exit addresses and no
coordinates. `load_stations` turns it into a routable catalogue:

1. **Dedupe** by OPIS Truckstop ID → 6,738 unique stations. Where an ID
   appears with several prices (different racks), the lowest listed price
   is kept.
2. **Geocode offline**, best precision first:
   - Nominatim POI match (`data/geocode_cache.json`) — the truck stop
     itself located in OpenStreetMap, accepted only within 25 miles of its
     city centroid;
   - GeoNames city centroid (`data/city_centroids.json`) — truck stops sit
     at interstate exits in/near their named town, so the centroid is
     typically within a few miles of the real location;
   - otherwise the station is stored without coordinates and excluded from
     routing (counted in the load report; nothing is fabricated).
3. Result: **6,583 of 6,738 stations (97.7%) usable for routing**. Each
   station records its geocode precision. Runtime requests never geocode
   stations.

### Candidate selection

Stations live in an in-memory 0.5° grid index. For a route, only stations
in grid cells the route passes through are projected onto the polyline,
yielding each station's **mile marker** (distance along route) and
**detour** (2 × perpendicular distance). Stations beyond the corridor
(default 5 miles one-way) are dropped. A 1,300-mile route considers
~110–160 candidates out of 6,583 stations.

### Optimiser (exact DP)

State `A[i][f]` = minimum money spent to arrive at station *i* with *f*
gallons in the tank (fuel discretized to 0.1-gal steps, arrivals floored
so fuel is never overstated). At each station the truck may pass through
or stop: stopping burns the detour fuel (half to reach the pumps — so a
stop is only possible with enough fuel on board — half returning), then
buys any amount up to a full tank. Transitions to later stations burn the
leg's fuel. The stop transition uses a prefix-minimum trick to stay O(F)
per station; propagation is a shifted vector minimum. The optimal plan is
recovered by backtracking.

The classic greedy ("buy just enough to reach the next cheaper station")
is *not* used: with detours it is provably wrong — it will chase a
slightly cheaper station whose detour costs more than the saving. The DP
handles detours exactly. The test suite verifies the DP against an
independent brute-force optimiser on 300 random cases.

**Assumptions** (also echoed in every API response): the vehicle starts
with a full tank; `fuel_cost_usd` is money spent at en-route stops;
detours are modelled as round-trip off-route distance (2 × perpendicular
distance to the route polyline).

## Performance (measured on this machine)

| Scenario | Time |
|---|---|
| Cold request (2 geocodes + OSRM + planning) | 1.9–4.3 s (network-bound) |
| External calls cached, plan recomputed (1,300-mi route, 128 candidates) | ~0.7 s |
| Full cache hit | ~0.02 s |

The local pipeline (candidate projection + DP) runs in tens of
milliseconds; cold latency is dominated by the two free public APIs.

## Design decisions & limitations

- **Free, keyless APIs only.** OSRM (routing) and Nominatim (geocoding)
  public instances; both are used within their fair-use policies (valid
  User-Agent, ≤1 req/s for Nominatim, aggressive caching, no bulk runtime
  use). For production traffic, self-host OSRM/Nominatim or use a
  commercial provider — the clients are isolated in
  `fuelroute/services/routing.py` and `geocoding.py`.
- **Geocode precision.** Most stations use city centroids, so a station's
  detour can be off by a few miles (more in large metros). The corridor
  parameter absorbs this; POI-level refinement via Nominatim improves
  stations incrementally and `load_stations` picks up upgrades on re-run.
- **Detour model.** Perpendicular distance × 2 approximates the
  off-route drive; real exit-to-station road distance varies. A
  production version would route station detours through OSRM for the
  shortlisted stops.
- **Prices are static** (the supplied snapshot). The optimiser is
  price-source agnostic; a live feed would slot into `load_stations`.
- **Single route, fastest path.** OSRM's fastest driving route is used;
  alternative routes are out of scope.
- SQLite + in-memory index suit this scale (6.7k stations); PostGIS would
  be the production upgrade path.

## Tests

```bash
python manage.py test
```

16 tests: optimiser hand-computed cases (including detour traps),
optimality vs. brute force on 300 random cases, CSV dedupe/geocoding
assignment, and API tests with OSRM/Nominatim mocked (no network needed).

## Project layout

```
config/                 Django project (settings, urls)
fuelroute/
  models.py             Station catalogue
  views.py              /api/health/, /api/route-fuel/, /demo/
  serializers.py        request validation
  services/
    geocoding.py        Nominatim client (cached)
    routing.py          OSRM client (cached)
    geometry.py         haversine + polyline projection
    stations.py         grid index + corridor candidates
    optimizer.py        exact DP fuel-stop planner
    planner.py          orchestration + response shaping
  management/commands/load_stations.py
  templates/fuelroute/demo.html
  tests/                optimizer / loader / API tests
data/                   supplied CSV + geocoding artefacts
samples/                saved API responses for five routes
```
