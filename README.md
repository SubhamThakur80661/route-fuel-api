# Route Fuel API

**Provably cheapest fuel stops for US driving routes** — a Django API that
finds the route, then computes the minimum-cost set of fuel stops for a
vehicle with a 500-mile tank range at 10 mpg, using the supplied OPIS
fuel-price dataset. The optimiser is exact (not greedy), accounts for the
fuel burned on station detours, and is verified against an independent
brute-force solver on 300 random cases.

Built for the Spotter Backend (Django) Engineer assessment.

**▶ Live demo:** <https://route-fuel-api.onrender.com/demo/> ·
**API:** `POST https://route-fuel-api.onrender.com/api/route-fuel/` ·
**Health:** <https://route-fuel-api.onrender.com/api/health/>

![Demo](docs/demo.jpg)

## Why not greedy?

The obvious strategy — drive, and fill the tank whenever you stop — is
expensive. So is the classic greedy rule ("buy just enough to reach the
next cheaper station"): once a station sits off-route, chasing a slightly
cheaper price can burn more in detour fuel than it saves. This API instead
solves the problem exactly with dynamic programming over
(station, fuel-level) states, detour fuel included, then refines purchase
amounts to the continuous optimum on the chosen stop sequence.

Measured against the fill-up-at-every-stop baseline on the same stops:

| Route | Optimal plan | Fill up everywhere | Saved |
|---|---:|---:|---:|
| Seattle → Denver (1,302.8 mi, 6 stops) | $261.59 | $597.65 | **$336.06 (56%)** |
| Dallas → Chicago (966.5 mi, 3 stops) | $137.13 | $151.28 | **$14.15 (9%)** |
| Atlanta → Dallas (782.6 mi, 1 stop) | $80.01 | $81.84 | $1.83 (2%) |

The Dallas plan shows the mechanism at gallon scale. It fills up at
Hooks, TX ($2.8173/gal, the cheapest fuel on the route), then stops
again just 15 miles later at Texarkana, TX ($2.8573/gal) to buy a
1.56-gallon splash — Texarkana is cheaper than the next stop, Steele,
MO ($2.9757/gal), so the plan tops the tank right up there and buys
29.12 gal at Steele instead of ~30.6. Every gallon is bought at the
cheapest station that can supply it, and no detour is taken unless it
pays for itself. On Seattle → Denver the same logic arrives at three
stops with essentially zero gallons in the tank — arriving empty by
design, because carrying fuel bought at a higher price is waste.

## Quick start

Try the hosted API (free tier — first request after idle may take ~30 s
to wake):

```bash
curl -X POST https://route-fuel-api.onrender.com/api/route-fuel/ \
  -H 'Content-Type: application/json' \
  -d '{"start": "Dallas, TX", "finish": "Chicago, IL"}'
```

Or run it locally:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py load_stations     # loads + geocodes the station catalogue
python manage.py runserver
```

Then open <http://127.0.0.1:8000/demo/>. A Postman collection is included
(`postman_collection.json`); full sample responses for five routes live
in `samples/`.

## API

### `POST /api/route-fuel/`

| Field | Type | Default | Notes |
|---|---|---|---|
| `start` | string | — | Place name (`"Dallas, TX"`) or `"lat,lng"` |
| `finish` | string | — | Place name or `"lat,lng"` |
| `range_miles` | number | 500 | Miles per full tank (min 50) |
| `mpg` | number | 10 | Fuel economy |
| `corridor_miles` | number | 5 | Max one-way straight-line distance from route to a station; detour fuel is included in the plan |
| `initial_fuel_fraction` | number | 1.0 | Starting fuel as a fraction of the tank (0–1). `0` is feasible only if a station is reachable at the start point, else `422` |
| `arrival_reserve_gallons` | number | 0 | Fuel that must remain on arrival (0 to tank size); the plan buys extra to honour it |

Response for Dallas → Chicago (route geometry abridged; full body in
`samples/dallas-chicago.json`):

```json
{
  "start":  {"query": "Dallas, TX", "resolved": "Dallas, Dallas County, Texas, United States",
             "latitude": 32.7762719, "longitude": -96.7968559},
  "finish": {"query": "Chicago, IL", "resolved": "Chicago, South Chicago Township, Cook County, Illinois, United States",
             "latitude": 41.8755616, "longitude": -87.6244212},
  "parameters": {"range_miles": 500.0, "mpg": 10.0, "corridor_miles": 5.0, "tank_gallons": 50.0,
                 "initial_fuel_fraction": 1.0, "initial_fuel_gallons": 50.0, "arrival_reserve_gallons": 0.0,
                 "assumption": "Vehicle starts with a full tank; fuel_cost_usd is money spent at en-route stops, consumption_cost_usd values all fuel burned."},
  "route": {"distance_miles": 966.5, "duration_hours": 17.02, "duration_minutes": 1021.0,
            "geojson": {"type": "Feature", "geometry": {"type": "LineString", "coordinates": ["..."]}}},
  "fuel_stops": [
    {"name": "EXTRA MILE TRUCK STOP", "city": "Hooks", "state": "TX", "opis_id": "68256",
     "latitude": 33.46623, "longitude": -94.28853, "mile_marker": 162.8,
     "detour_miles_round_trip": 1.14, "price_per_gallon": 2.8173,
     "coordinate_precision": "city_centroid",
     "gallons_bought": 16.33, "cost_usd": 46.02, "fuel_on_arrival_gallons": 33.67,
     "fuel_after_refuelling_gallons": 50.0},
    {"name": "RACETRAC #2641", "city": "Texarkana", "state": "TX", "opis_id": "73074",
     "latitude": 33.4733, "longitude": -94.043683, "mile_marker": 177.6,
     "detour_miles_round_trip": 0.43, "price_per_gallon": 2.8573,
     "coordinate_precision": "poi",
     "gallons_bought": 1.56, "cost_usd": 4.45, "fuel_on_arrival_gallons": 48.44},
    {"name": "DEERFIELD TRAVEL CENTER", "city": "Steele", "state": "MO", "opis_id": "66643",
     "latitude": 36.08396, "longitude": -89.82925, "mile_marker": 515.1,
     "detour_miles_round_trip": 2.12, "price_per_gallon": 2.9757,
     "coordinate_precision": "city_centroid",
     "gallons_bought": 29.12, "cost_usd": 86.66, "fuel_on_arrival_gallons": 16.12}
  ],
  "totals": {"stops": 3, "miles_driven_incl_detours": 970.1, "gallons_purchased": 47.01,
             "gallons_consumed": 97.01, "fuel_cost_usd": 137.13,
             "consumption_cost_usd": 282.98, "cost_per_mile_usd": 0.2917,
             "fuel_remaining_on_arrival_gallons": 0.0},
  "meta": {"candidate_stations_considered": 156, "cache": "miss",
           "external_calls": {"geocodes": 2, "routes": 1},
           "price_source": "OPIS dataset supplied with the assignment (observation date and fuel type not specified; treated as USD/gallon)",
           "response_time_ms": 3326}
}
```

Totals reconcile exactly: starting tank (50.0) + purchased (47.01) −
consumed (97.01) = fuel remaining on arrival (0.0). Two cost figures
are reported: `fuel_cost_usd` is the en-route spend (money handed over
at stops — $0 on trips the starting tank covers), while
`consumption_cost_usd` values *all* fuel burned over the trip distance
at the trip's weighted-average price paid (or the catalogue mean price
when nothing was purchased), with `cost_per_mile_usd` derived from it.
`meta` also reports
the external calls actually made and discloses the price source, so the
"one routing call" claim and the price provenance are checkable in every
response.

Each fuel stop carries `coordinate_precision`: `"poi"` when the station
was geocoded to its actual location, `"city_centroid"` when only the
city centre is known — centroid stops are approximate (the demo labels
them "approx. location"), so their detour is an estimate. Detours
everywhere are straight-line estimates: twice the perpendicular
distance from the route polyline, with the detour fuel included in the
optimiser's cost model. The demo's corridor slider and the API default
agree (5 miles).

**Rate limits.** Route planning is throttled to 30 requests/minute per
anonymous client (scoped DRF throttle; `429` beyond that), autocomplete
to 60/minute, and `/api/health/` is exempt. The API is read-only:
there are no station write endpoints, and DRF permissions default to
authenticated with only the three public endpoints explicitly open.

### `GET /api/geocode-suggest/?q=<text>`

US place autocomplete for the demo: up to 5 Nominatim suggestions as
`[{"label": ..., "lat": ..., "lng": ...}]`, cached 1h. Queries under
3 characters return `[]` without an upstream call. Selecting a
suggestion submits its coordinates directly, so no second geocode is
needed.

### Errors

All errors use a unified `{"error": ...}` envelope:

| Status | Meaning | Example |
|---|---|---|
| `400` | Unresolvable place or invalid parameters | `{"error": "range_miles: Ensure this value is greater than or equal to 50."}` |
| `400` | Start and finish resolve to the same location | `{"error": "Start and finish are the same location."}` |
| `400` | Raw coordinates outside the USA (assignment scope is US routes) | `{"error": "Coordinates '51.5074,-0.1278' are outside the USA; this service only plans routes within the USA."}` |
| `422` | Unroutable pair, or a route segment with no station reachable within one tank — the uncovered segment is named | see below |
| `502` | Upstream map service (Nominatim/OSRM) unavailable or returned malformed data | `{"error": "Geocoding service unavailable: ..."}` |
| `429` | Rate limit exceeded (30/min planning, 60/min autocomplete) | DRF throttle body |

Real `422` body (Dallas → Chicago with `range_miles: 50`):

```json
{"error": "No fuel station reachable between mile 588 and mile 642: gap of 54 miles exceeds the 50-mile tank range.",
 "detail": {"uncovered_segment_miles": [588.0, 642.3],
            "hint": "Increase corridor_miles or range_miles, or check station coverage along this segment."}}
```

### `GET /api/health/`

```json
{"status": "ok", "stations_loaded": 6626, "stations_geocoded": 6583}
```

### `GET /demo/`

Interactive Google Maps-style demo: directions panel with US place
autocomplete, swap and live-GPS origin; vehicle sliders (range, mpg,
detour corridor, starting fuel, arrival reserve) wired straight to the
API parameters; a plan-status stepper (validate → locations → route →
fuel plan) with honest failure states, and a stale-result guard that
dims the previous route while a new one is planned. Results show the
route they belong to, trip fuel cost vs en-route spend, fuel
purchased/consumed/remaining, and numbered stop cards that explain
*why* each stop is recommended (cheapest on route, splash-and-dash,
cheaper than the next station) with fuel after refuelling. Map markers
and stop cards highlight each other; **Start** runs a simulated drive
(or follows live GPS on-route) to an arrival summary. Satellite,
streets and dark layers; responsive down to phone widths.

## How it works

```mermaid
flowchart LR
    A[POST /api/route-fuel/] --> B[Nominatim geocode ≤2 calls, cached]
    B --> C[OSRM driving route — 1 call, cached]
    C --> D[Grid index + projection: 6,583 stations → ~150 candidates]
    D --> E[Exact DP optimiser incl. detour fuel]
    E --> F[GeoJSON route + stops + totals + meta]
    G[(OPIS CSV · 8,151 rows)] --> H[load_stations: US filter + mean-price dedupe + offline geocode]
    H --> D
```

**External calls per uncached request: at most 3** (2 geocodes + 1 route),
and zero on a cache hit (~20 ms). Planning itself runs in tens of
milliseconds; cold latency (1.8–3.5 s) is dominated by the two free public
APIs. Station projection uses a segment bounding-box prefilter, 2.5×
faster than a naive scan on the Seattle → Denver route.

### Candidate selection

Stations live in an in-memory 0.5° grid index. For a route, only stations
in grid cells the route passes through are projected onto the polyline,
yielding each station's **mile marker** (distance along route) and
**detour** (2 × straight-line perpendicular distance; the fuel for that
detour is charged in the optimiser). Stations beyond the corridor
(default 5 miles one-way, same as the demo slider) are dropped. A 1,300-mile route considers ~112
candidates out of 6,583 routable stations.

### Optimiser (exact DP + continuous refinement)

State `A[i][f]` = minimum money spent to arrive at station *i* with *f*
gallons in the tank (fuel discretized to 0.1-gal steps, arrivals floored
so fuel is never overstated). At each station the truck may pass through
or stop: stopping burns the detour fuel (half to reach the pumps — so a
stop is only possible with enough fuel on board — half returning), then
buys any amount up to a full tank. Transitions to later stations burn the
leg's fuel. The stop transition uses a prefix-minimum trick to stay O(F)
per station; propagation is a shifted vector minimum. The optimal stop
sequence is recovered by backtracking, then purchase amounts are refined
to the continuous optimum on that sequence with the look-ahead rule (buy
only enough to reach the next cheaper stop), so reported totals reconcile
exactly. The test suite verifies the optimiser against an independent
brute-force solver on 300 random cases.

**Assumptions** (also echoed in every API response): the vehicle starts
with a full tank unless `initial_fuel_fraction` says otherwise (the DP
start state is that fraction of the tank; with 0 fuel a station must be
reachable at the start point, else `422`), and must arrive with at
least `arrival_reserve_gallons` (destination acceptance in the DP
requires it, so the plan buys extra when needed); `fuel_cost_usd` is
money spent at en-route stops while
`consumption_cost_usd` values all fuel burned (weighted-average price
paid, or the catalogue mean when nothing is purchased); detours are
modelled as round-trip off-route distance (2 × perpendicular distance
to the route polyline).

## Benchmarks (saved responses in `samples/`)

| Route | Distance | Stops | Candidates | En-route spend | Trip fuel cost | Fill-up cost | Saved |
|---|---:|---:|---:|---:|---:|---:|---:|
| Dallas → Chicago | 966.5 mi | 3 | 156 | $137.13 | $282.98 ($0.2917/mi) | $151.28 | $14.15 (9%) |
| Seattle → Denver | 1,302.8 mi | 6 | 112 | $261.59 | $422.99 ($0.3228/mi) | $597.65 | $336.06 (56%) |
| Atlanta → Dallas | 782.6 mi | 1 | 116 | $80.01 | $220.63 ($0.2812/mi) | $81.84 | $1.83 (2%) |
| Los Angeles → Phoenix | 372.6 mi | 0 | 33 | $0.00 | $127.29 ($0.3416/mi) | $0.00 | — (one tank) |
| New York → Boston | 213.5 mi | 0 | 36 | $0.00 | $72.93 ($0.3416/mi) | $0.00 | — (one tank) |

## Station data quality

The supplied CSV has 8,151 rows with highway-exit addresses and no
coordinates — and it is not all usable as-is. `load_stations` validates
and cleans it into a routable catalogue, printing an import report so
every dropped row is accounted for:

| Import step | Rows / stations |
|---|---:|
| Rows read | 8,151 |
| Exact duplicate rows dropped | 26 |
| Non-US (Canadian) rows excluded — assignment scope is US routes | 620 |
| US rows remaining | 7,505 |
| Unique US stations (by OPIS Truckstop ID) | 6,626 |
| OPIS IDs with multiple price observations | 567 (487 with conflicting prices) |
| Stations loaded | 6,626 |

1. **Filter to the USA.** 620 rows are Canadian stations (AB/BC/MB/NB/
   NS/ON/QC/SK/YT); the assignment plans routes within the USA, so they
   are excluded rather than silently offered as stops.
2. **Dedupe by OPIS ID, averaging prices.** 567 IDs appear with several
   price observations (different racks, or repeated observations) and
   487 of those disagree. Keeping the minimum would systematically
   understate trip cost, so the station price is the **mean of its
   observations** — a documented, unbiased choice rather than a
   flattering one.
3. **Geocode offline**, best precision first; every station records
   which tier it got:

   | Precision tier | Stations | Source |
   |---|---:|---|
   | POI match | 2,277 | The truck stop itself in OpenStreetMap (Nominatim), accepted only within 25 miles of its city centroid |
   | City centroid | 4,306 | GeoNames centroid of the named town — truck stops sit at interstate exits in/near town, typically within a few miles |
   | Excluded | 43 | No reliable coordinates; stored without coordinates and excluded from routing rather than guessed |

4. Result: **6,583 of 6,626 US stations (99.4%) usable for routing**,
   each carrying its geocode precision. Runtime requests never geocode
   stations.

## Design decisions & limitations

- **Free, keyless APIs only.** OSRM (routing) and Nominatim (geocoding)
  public instances, used within their fair-use policies (valid
  User-Agent, ≤1 req/s Nominatim throttle, aggressive caching, one retry
  with backoff, no bulk runtime use). Upstream failures surface as `502`,
  never as misleading client errors. For production traffic, self-host
  OSRM/Nominatim or use a commercial provider — the clients are isolated
  in `fuelroute/services/routing.py`, `geocoding.py` and `upstream.py`.
- **Geocode precision.** Most stations use city centroids, so a station's
  detour can be off by a few miles (more in large metros). This is
  disclosed per stop: the API returns `coordinate_precision`
  (`"poi"` vs `"city_centroid"`) and the demo marks centroid stops
  "approx. location". The corridor parameter absorbs the error;
  POI-level refinement improves stations incrementally and
  `load_stations` picks up upgrades on re-run.
- **Detour model.** Detours are straight-line corridor estimates
  (perpendicular distance × 2), not per-station road routing; real
  exit-to-station road distance varies. A production version would
  route detours through OSRM for the shortlisted stops.
- **Prices are the supplied OPIS snapshot, not live prices.** The
  source file does not state an observation date or fuel type; values
  are treated as USD per gallon, and duplicate observations are
  averaged (see Station data quality). The optimiser is price-source
  agnostic; a live feed would slot into `load_stations`.
- **Coverage is the 48 contiguous states** present in the dataset — it
  contains no AK/HI/DC records, so routes there return the 422
  uncovered-segment error rather than a plan.
- **Single route, fastest path.** OSRM's fastest driving route is used;
  alternative routes are out of scope.
- SQLite + in-memory index suit this scale (6.6k stations); PostGIS would
  be the production upgrade path.

## Tests

```bash
python manage.py test
```

66 tests, fully offline (OSRM/Nominatim mocked): optimiser hand-computed
cases including detour traps, optimality vs. brute force on 300 random
cases, partial starting fuel and arrival-reserve behaviour (including
zero-fuel starts), totals reconciliation, cache-hit identity, import
validation (US filtering, duplicate-price averaging, geocoding
assignment), per-stop coordinate-precision disclosure, throttle and
permission configuration, geocode-suggest shape/caching, and
API/upstream error paths (400/422/502, including same-location and
outside-USA rejections).

## Project layout

```
config/                 Django project (settings, urls)
fuelroute/
  models.py             Station catalogue
  views.py              /api/health/, /api/route-fuel/, /demo/
  serializers.py        request validation
  exceptions.py         unified {"error": ...} envelope
  services/
    planner.py          orchestration + response shaping
    geocoding.py        Nominatim client (throttled, cached)
    routing.py          OSRM client (cached)
    upstream.py         shared upstream HTTP + error handling
    geometry.py         haversine + polyline projection (bbox prefilter)
    stations.py         grid index + corridor candidates
    optimizer.py        exact DP fuel-stop planner
  management/commands/load_stations.py
  templates/fuelroute/demo.html
  tests/                optimizer / loader / API / upstream tests
data/                   supplied CSV + geocoding artefacts
samples/                saved API responses for five routes
docs/demo.jpg           demo screenshot
```
