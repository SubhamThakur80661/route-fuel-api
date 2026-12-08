# Route Fuel API

**Optimal fuel stops for US driving routes** — a Django API that routes a
trip, then computes the best set of fuel stops for your vehicle and
planning style, with every number reconciled and every assumption stated.

Built for the Spotter Backend (Django) Engineer assessment.

**▶ Live demo:** <https://route-fuel-api.onrender.com/demo/> ·
**API base:** `https://route-fuel-api.onrender.com/api/` ·
**Health:** <https://route-fuel-api.onrender.com/api/health/>

![Demo — Balanced plan, Dallas → Chicago](docs/demo-v12-planner.jpg)

| Mobile | Cheapest strategy (tight-leg warning) |
|---|---|
| ![Mobile demo](docs/demo-v12-mobile.jpg) | ![Cheapest strategy with tight-leg warning](docs/demo-v12-cheapest.jpg) |

## What it does

Given a start, a finish, and a vehicle (tank range or tank size + mpg),
the API returns a driving route plus a fuel plan: which stations to stop
at, how much to buy at each, and what it costs. Three planning
**strategies** are computed for every route and returned side by side in
`strategy_comparison`, so the trade-off is visible without extra calls:

| Strategy | Objective | Dallas → Chicago (500 mi range, 10 mpg) |
|---|---|---|
| `cheapest` (API default) | Minimum money spent at stops | **$124.88** · 2 stops · arrive 0.0 gal |
| `fewest_stops` | Fewest stops first, then minimum spend | **$127.08** · 1 stop · arrive 0.0 gal |
| `balanced` (demo default, Recommended) | Spend + $8/stop + $1.00/detour-mile, ≥10% tank arrival reserve, ≥3 gal purchases | **$141.56** · 2 stops · arrive 5.0 gal |

Honest totals throughout: **en-route spend** (cash handed over at stops)
is reported separately from **trip fuel cost** (value of all fuel
burned), distances reconcile exactly
(`planned_miles = base_route_miles + detour_miles_total`, legs sum to
planned), and savings vs. filling up at the same stops credit leftover
arrival fuel on both sides — so the optimizer never flatters itself.
Each stop carries `marginal_saving_usd`: what removing it would cost.
Legs at ≥95% of tank range are flagged as tight, with a warning.

## Quick start

Try the hosted API (free tier — first request after idle may take ~30 s):

```bash
curl -X POST https://route-fuel-api.onrender.com/api/route-fuel/ \
  -H 'Content-Type: application/json' \
  -d '{"start": "Dallas, TX", "finish": "Chicago, IL"}'
```

Run locally:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py load_stations     # loads + geocodes the station catalogue
python manage.py runserver          # demo at http://127.0.0.1:8000/demo/
python manage.py test               # 132 tests, fully offline
```

A Postman collection (`postman_collection.json`) and saved responses for
five routes (`samples/`) are included.

## API

### Endpoints

| Endpoint | Purpose |
|---|---|
| `POST /api/route-fuel/` | Plan a route + fuel stops |
| `GET /api/geocode-suggest/?q=<text>` | US place autocomplete (local index first) |
| `GET /api/health/` | `{"status": "ok", "stations_loaded": 6626, "stations_geocoded": 6582}` |
| `GET /demo/` | Interactive Google Maps-style demo |

### `POST /api/route-fuel/` — request

Only `start` and `finish` are required (place names or `"lat,lng"`).
Everything else has a sensible default:

| Field | Default | Notes |
|---|---|---|
| `range_miles` / `mpg` | 500 / 10 | Vehicle range per tank and fuel economy |
| `tank_gallons` + `starting_fuel_pct` | — | Tank-input mode: range = tank × mpg (overrides `range_miles`) |
| `strategy` | `"cheapest"` | `cheapest` · `fewest_stops` · `balanced` |
| `arrival_reserve_gallons` / `arrival_reserve_pct` | 0 / — | Fuel that must remain on arrival (Balanced defaults to 10%) |
| `initial_fuel_fraction` | 1.0 | Starting fuel, 0–1 of tank |
| `corridor_miles` | 5 | Max one-way distance from route to a station |
| `min_stop_arrival_gallons` / `min_purchase_gallons` / `stop_penalty_usd` | 0 | Drivability constraints (Balanced floors: 2 gal / 3 gal / $8) |
| `exclude_station_ids` | `[]` | OPIS IDs to exclude (powers the demo's "Skip stop") |
| `route_index` | cheapest-fuel | Pick a specific route alternative |
| `geometry` | `"full"` | `"simplified"` cuts the Dallas payload 787 KB → 78 KB; `"none"` omits it |

### Response (trimmed — full body in `samples/dallas-chicago.json`)

```json
{
  "strategy": "cheapest",
  "strategy_comparison": {
    "cheapest":     {"en_route_spend_usd": 124.88, "stops": 2, "planned_miles": 930.5, "arrival_fuel_gallons": 0.0},
    "fewest_stops": {"en_route_spend_usd": 127.08, "stops": 1, "planned_miles": 925.6, "arrival_fuel_gallons": 0.0},
    "balanced":     {"en_route_spend_usd": 141.56, "stops": 2, "planned_miles": 925.9, "arrival_fuel_gallons": 5.0}
  },
  "route": {"distance_miles": 925.4, "duration_minutes": 1038.2, "duration_basis": "free-flow, no traffic"},
  "fuel_stops": [
    {"name": "Kum N Go #0561", "city": "Springfield", "state": "MO", "mile_marker": 418.1,
     "price_per_gallon": 2.899, "gallons_bought": 42.05, "cost_usd": 121.90,
     "coordinate_confidence": "Approximate city-level", "marginal_saving_usd": 0.0},
    {"name": "One9 #1318", "city": "Strafford", "state": "MO", "mile_marker": 428.8,
     "price_per_gallon": 2.9857, "gallons_bought": 1.0, "cost_usd": 2.98,
     "coordinate_confidence": "Verified POI", "marginal_saving_usd": 0.03}
  ],
  "legs": [{"index": 0, "to_name": "Kum N Go #0561", "route_miles": 418.1, "detour_miles": 2.4, "planned_miles": 420.5, "tight": false}],
  "warnings": [{"code": "tight_leg", "message": "Tight leg — little margin: 497 mi of 500 mi range"}],
  "totals": {"stops": 2, "base_route_miles": 925.4, "detour_miles_total": 5.1, "planned_miles": 930.5,
             "gallons_purchased": 43.05, "gallons_consumed": 93.05,
             "en_route_spend_usd": 124.88, "total_fuel_cost_usd": 269.92,
             "fuel_remaining_on_arrival_gallons": 0.0, "savings_vs_fillup_usd": 0.03},
  "alternatives": [{"index": 0, "distance_miles": 966.5, "en_route_spend_usd": 137.13, "is_fastest": true},
                   {"index": 1, "distance_miles": 925.4, "en_route_spend_usd": 124.88, "is_cheapest_fuel": true}],
  "meta": {"candidate_stations_considered": 146, "external_calls": {"geocodes": 2, "routes": 2},
           "price_source": "OPIS snapshot dataset — fuel type & observation date not specified in source; demo prices, not live"}
}
```

Totals reconcile exactly: starting fuel + purchased − consumed = fuel
remaining on arrival. Route alternatives arrive in the same routing
lookup; the cheapest-fuel one is selected by default and the fastest is
flagged.

### Errors

Structured envelope `{"error": {"code", "message", "fields"?, "detail"?}}`:

| Status | Code | Meaning |
|---|---|---|
| 400 | `validation_error` / `geocoding_failed` / `same_location` | Bad input (per-field messages included) |
| 400 | `outside_usa` | Endpoint outside the USA (bundled boundary polygons — Toronto/Mexico City rejected) |
| 422 | `infeasible_route` | A segment has no reachable station; `detail` carries the gap and a suggested range |
| 422 | `outside_coverage` / `routing_failed` | In the USA but off the contiguous road network, or no driving route |
| 429 | `rate_limited` | 30/min planning, 60/min autocomplete (health exempt) |
| 502 | `upstream_unavailable` | Every provider for a step is down (never a misleading client error) |

## How the optimizer works

Greedy rules fail here: chasing a slightly cheaper station can burn more
in detour fuel than it saves. Instead, a **dynamic program** over
(station, fuel-level) states (0.1-gal grid, arrivals floored so fuel is
never overstated) finds the optimal stop sequence with detour fuel
charged at every stop — half the detour to reach the pumps, half
returning. Purchase amounts are then refined to the continuous optimum
on that sequence (buy only enough to reach the next cheaper stop), so
reported totals reconcile to the cent. Fewest-stops uses a lexicographic
objective (a stop penalty large enough to dominate any price difference);
Balanced adds its documented weights and reserve floors. All weights
live in one config block (`STRATEGIES` / `BALANCED_*` in
`fuelroute/services/planner.py`).

**Verification:** the DP is checked against an independent brute-force
solver on 300 random cases, and the fewest-stops objective against a
brute-force lexicographic solver on 120 random small networks.

**Detours:** the optimizer plans with corridor estimates (2 ×
straight-line distance to the route). Afterwards, each recommended
stop with POI-verified coordinates gets a **real road-network detour**
from the routing provider; the plan is re-simulated and adopted only if
it stays feasible, otherwise the estimate plan is returned with
`detour_fallback: true`. The response always states its detour basis
(`detour_source`). City-centroid stops keep estimate detours, shown as a
range.

## Data & honesty

- **Prices** come from the OPIS snapshot dataset supplied with the
  assignment. **Fuel type and observation date are not specified in the
  source — these are demo prices, not live.** Values are treated as
  USD/gallon. Duplicate observations per station are averaged (keeping
  the minimum would systematically understate cost); each stop exposes
  its observation count and min/max.
- **Stations:** 8,151 CSV rows → 6,626 unique US stations (Canadian
  rows excluded; assignment scope is US routes) → **6,582 routable
  (99.3%)**. Coordinates are tiered and disclosed per stop:
  `Verified POI` (2,241 — the truck stop itself in OpenStreetMap) or
  `Approximate city-level` (4,341 — town centroid; detours are
  estimates). 44 stations without reliable coordinates are excluded
  rather than guessed.
- **Times** are provider free-flow estimates — no live traffic — and
  labelled as such (`duration_basis`).
- **Savings** are like-for-like: the fill-up baseline fills to full at
  the same stops, and leftover arrival fuel is credited on both plans.
  On Seattle → Denver the true saving is $2.70 (1.0%), not the $122.08
  spend difference — the optimizer's win is not buying fuel you don't
  need yet, at the cheapest reachable stations.

## Architecture

```mermaid
flowchart LR
    A[POST /api/route-fuel/] --> B[Geocode: Nominatim → local index → Photon]
    B --> C[Route: OSRM → Valhalla fallback, alternatives in one lookup]
    C --> D[Grid index + projection: 6,582 stations → ~150 candidates]
    D --> E[Detour-aware DP optimizer]
    E --> F[Real-detour recheck → response + meta]
    G[(OPIS CSV · 8,151 rows)] --> H[load_stations: US filter, mean-price dedupe, offline geocode]
    H --> D
```

- **Providers:** free, keyless public APIs, each with a fallback —
  OSRM → Valhalla for routing (the public OSRM server rejects some
  cloud egress IPs), Nominatim → local place index → Photon for
  geocoding. One retry with backoff per provider; `502` only when every
  provider for a step is down.
- **External calls:** at most 3 per uncached request (2 geocodes + 1
  route lookup carrying the alternatives), zero on a cache hit; actual
  counts are reported in `meta.external_calls`. Autocomplete is served
  from a local index (430 major US cities + every station town) and
  usually makes no upstream call.
- **Caching:** process-local caches for routes, geocodes, suggestions,
  and real detours. **Rate limits:** 30/min planning, 60/min
  autocomplete, health exempt. The API is read-only — no station write
  endpoints.
- **Stack:** Django 5.2 + DRF, SQLite + in-memory 0.5° grid index
  (right-sized for 6.6k stations), gunicorn on Render.

## Testing

```bash
python manage.py test
```

**132 tests**, fully offline (all providers mocked): optimizer
hand-computed cases and detour traps, brute-force optimality (300 DP
cases, 120 lexicographic cases), strategy comparison and reserve
enforcement, distance reconciliation, tank-input mode, tight-leg
warnings, real-detour feasibility recheck, like-for-like savings,
totals reconciliation, import validation (US filtering, duplicate-price
averaging, POI boundary rejection, atomic reload), US-boundary
validation, autocomplete ranking, error envelope, throttles and
permissions. The demo is covered by a Playwright QA matrix (99+ checks:
strategy switching and consistency, comparison cards, tank mode,
tight-leg badges, 422 gap highlight, preview drive, deep links,
skip-stop, mobile layout).

## Known limitations & roadmap

- **Prices are a snapshot, not live** — a live feed would slot into
  `load_stations`; the optimizer is price-source agnostic.
- **City-centroid coordinates** (4,341 stations) make some detours
  estimates; POI refinement improves stations incrementally on re-run.
- **Process-local caching** suits a single worker; shared Redis caching
  is the scale-out step, along with self-hosted/commercial routing and
  geocoding providers for production traffic guarantees.
- **Coverage** is the contiguous US road network; AK/HI/PR endpoints
  return `422 outside_coverage`.
- Roadmap: live price provider, vehicle profiles, trip export
  (PDF/CSV + navigation links), traffic-aware ETAs.

## Project layout

```
config/                 Django project (settings, urls)
fuelroute/
  views.py              /api/health/, /api/route-fuel/, /api/geocode-suggest/, /demo/
  serializers.py        request validation
  services/
    planner.py          orchestration, strategies, response shaping
    optimizer.py        detour-aware DP fuel-stop planner
    routing.py          OSRM → Valhalla fallback (cached)
    geocoding.py        Nominatim → local index → Photon + US boundary checks
    stations.py         grid index + corridor candidates
    upstream.py         shared upstream HTTP (retry, backoff, call accounting)
  management/commands/load_stations.py
  templates/fuelroute/demo.html
  tests/                optimizer / loader / API / upstream tests
data/                   supplied CSV + geocoding artefacts + place index
samples/                saved API responses for five routes
docs/                   demo screenshots
```
