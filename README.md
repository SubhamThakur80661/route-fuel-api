# Route Fuel API

**Cheapest fuel stops for US driving routes** — a Django API that finds
the route, then computes the minimum-cost set of fuel stops for a vehicle
with a 500-mile tank range at 10 mpg, using the supplied OPIS fuel-price
dataset. The optimizer is a detour-aware dynamic program (not greedy):
the stop sequence is optimal on a 0.1-gallon grid under the corridor
detour model, purchases are then refined continuously, and recommended
stops' detours are re-measured on the road network with a feasibility
re-check, and the DP core
is verified against an independent brute-force solver on 300 random
cases. Route alternatives from a single routing call are compared by
fuel cost, and every stop carries a marginal proof — what removing it
would cost.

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

Measured against filling to full at the *same stops*, like-for-like:
both plans' leftover arrival fuel is credited at the plan's
weighted-average purchase price before comparing (the fill-up plan
arrives holding fuel it paid for, so raw spend alone would flatter the
optimizer):

| Route | Optimal spend | Fill-up spend | Like-for-like saving | Spend-only difference |
|---|---:|---:|---:|---:|
| Seattle → Denver (1,302.8 mi, 6 stops) | $261.59 | $383.67 | **$2.70 (1.0%)** | $122.08 |
| Dallas → Chicago (925.4 mi, 2 stops) | $124.88 | $125.85 | $0.03 (0.0%) | $0.97 |
| Atlanta → Dallas (782.6 mi, 1 stop) | $80.01 | $81.85 | $0.00 (0.0%) | $1.84 |

The honest reading: on Seattle → Denver the fill-up plan spends $122.08
more en route but arrives with 36.99 gal still in the tank ($119.39 of
fuel at the plan's average price), so the true saving is $2.70 — the
optimizer's real win there is *not buying fuel you don't need yet*, and
buying what you do need at the cheapest reachable stations. Savings
percentages are direction-consistent (Dallas → Chicago 0.0%,
Chicago → Dallas 2.5%) because leftover fuel is credited on both sides.

The Dallas plan shows the mechanism at gallon scale. The routing call
returns two alternatives: the fastest (966.5 mi, 17 h 1 min, $137.13 of
fuel over 3 stops) and a shorter one via Springfield, MO (925.4 mi,
17 h 18 min, $124.88 over 2 stops) — the API selects the cheapest-fuel
alternative and flags the fastest. On the chosen route the plan buys
42.05 gal at Springfield ($2.899/gal), then a 1.00-gal splash 11 miles
later at Strafford ($2.9857/gal): Strafford is cheaper than anything
reachable after it, so topping up there beats carrying Springfield fuel
the whole way. The response proves each stop earns its place:
`marginal_saving_usd` re-runs the optimizer without that station
(removing Strafford costs +$0.03; removing Springfield costs +$0.00 —
an equal-cost station nearby takes over). The demo's **Balanced** strategy (see
[Strategies](#strategies)) removes such micro-stops and the
arrive-empty stops the raw optimum prefers on Seattle → Denver, where
three stops are reached with essentially zero gallons — optimal on
paper, fragile on the road.

## Strategies

The `strategy` parameter selects the planning objective. Every strategy
enforces the same hard constraints — station reachability, tank
capacity, non-negative purchases, detour fuel counted — and differs
only in what it optimizes. All three are computed for every route
alternative and returned in `strategy_comparison`, so a caller can show
the trade-off without extra requests. The API default is `cheapest`;
the demo defaults to `balanced` and marks it Recommended.

| Strategy | Objective | Extra constraints |
|---|---|---|
| `cheapest` (API default) | Minimum money spent at stops | — |
| `fewest_stops` | Fewest stops first, then minimum spend (lexicographic; implemented as a stop penalty large enough to dominate any fuel-price difference, and verified against a brute-force lexicographic solver on random small networks) | — |
| `balanced` (demo default) | Spend + **$8 per stop** + **$1.00 per detour mile** (detour time valued at $30/h ÷ 30 mph) | Arrival reserve ≥ 10% of tank (configurable via `arrival_reserve_pct`), ≥ 2 gal on arrival at every stop, purchases ≥ 3 gal |

Weights live in one place: `STRATEGIES` / `BALANCED_*` constants in
`fuelroute/services/planner.py`. Explicit request parameters
(`arrival_reserve_gallons`, `min_stop_arrival_gallons`,
`min_purchase_gallons`, `stop_penalty_usd`) can only *raise* the
Balanced floors, never lower them. The earlier Safe-plan toggle was
folded into Balanced — one control, no duplication.

Dallas → Chicago at defaults (500 mi range, 10 mpg), measured against
the live router:

| Strategy | Pay | Stops | Planned | Arrive with |
|---|---:|---:|---:|---:|
| Cheapest | $124.88 | 2 | 930.5 mi | 0.0 gal |
| Fewest stops | $127.08 | 1 | 925.6 mi | 0.0 gal |
| Balanced | $141.56 | 2 | 925.9 mi | 5.0 gal |

### Distance definitions

`base_route_miles` is the routed distance with no fuel stops.
`detour_miles_total` is the sum of stop detours (route point → station
→ route point). `planned_miles = base_route_miles +
detour_miles_total`, and `legs[]` breaks the trip into per-leg planned
distances (each leg includes its destination stop's detour; the legs
sum to `planned_miles` exactly). Any leg at ≥ 95% of full-tank range
is flagged in `warnings[]` as a `tight_leg` ("Tight leg — little
margin" in the demo).

### Real road detours

The optimizer works with corridor detour estimates (2 × straight-line
distance). After optimization, each *recommended* stop whose
coordinates are POI-verified gets a road-network detour from the
routing provider (route point → station → route point, cached per
station + route point). Purchases stay as planned; the plan is
re-simulated with the real detours and adopted only if it stays
feasible (stop arrivals, tank capacity, arrival reserve). Otherwise
the estimate plan is returned with `detour_fallback: true` and a
warning — the response always says which detour basis it used
(`detour_source`). City-centroid stations keep estimate detours,
displayed as a range (0.7×–1.4×) because their coordinates are
city-level, not the station's. Detour lookups count in
`meta.external_calls`.

### Data honesty

Prices come from the OPIS snapshot dataset supplied with the
assignment: **fuel type and observation date are not specified in the
source; demo prices, not live.** Each stop carries
`coordinate_confidence` — `Verified POI` or `Approximate city-level`.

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
| `start_label` / `finish_label` | string | — | Human-readable endpoint labels (e.g. from autocomplete); echoed as `start.query`/`finish.query` so coordinates are never shown as names. Responses also carry `input_type`: `"place"` or `"coordinates"` |
| `min_stop_arrival_gallons` | number | 0 | Minimum fuel on board when arriving at every stop (drivable plans; Balanced uses 2) |
| `strategy` | string | `"cheapest"` | `cheapest` · `fewest_stops` · `balanced` (see Strategies) |
| `arrival_reserve_pct` | number | — | Arrival reserve as % of tank (0–100); Balanced defaults to 10 |
| `tank_gallons` | number | — | Tank-input mode: tank size in gallons; range = tank × mpg (overrides `range_miles`) |
| `starting_fuel_pct` | number | — | Starting fuel as % of tank (0–100); overrides `initial_fuel_fraction` |
| `min_purchase_gallons` | number | 0 | Purchases are rounded up to at least this many gallons; stops that cannot reach it are dropped when the route still bridges |
| `stop_penalty_usd` | number | 0 | Fixed cost per stop in the optimizer objective (spend is still reported separately), so micro-stops must earn their place |
| `exclude_station_ids` | string[] | [] | OPIS IDs to exclude — powers the demo's "Skip stop" re-plan |
| `route_index` | integer | cheapest-fuel | Select a specific route alternative by index |
| `geometry` | `"full"`/`"simplified"`/`"none"` | `"full"` | Route geometry detail. `simplified` is Douglas-Peucker (~45 m tolerance) and cuts the Dallas payload from 787 KB to 78 KB; the demo uses it |

Response for Dallas → Chicago (route geometry abridged; full body in
`samples/dallas-chicago.json`):

```json
{
  "start":  {"query": "Dallas, TX", "input_type": "place", "resolved": "Dallas, Dallas County, Texas, United States",
             "latitude": 32.7762719, "longitude": -96.7968559},
  "finish": {"query": "Chicago, IL", "input_type": "place", "resolved": "Chicago, South Chicago Township, Cook County, Illinois, United States",
             "latitude": 41.8755616, "longitude": -87.6244212},
  "parameters": {"range_miles": 500.0, "mpg": 10.0, "corridor_miles": 5.0, "tank_gallons": 50.0,
                 "initial_fuel_fraction": 1.0, "initial_fuel_gallons": 50.0, "arrival_reserve_gallons": 0.0,
                 "min_stop_arrival_gallons": 0.0, "min_purchase_gallons": 0.0, "stop_penalty_usd": 0.0,
                 "excluded_station_ids": [],
                 "assumption": "Vehicle starts with a full tank; en_route_spend_usd is money spent at en-route stops, total_fuel_cost_usd values all fuel burned."},
  "route": {"distance_miles": 925.4, "duration_hours": 17.3, "duration_minutes": 1038.2,
            "duration_basis": "free-flow, no traffic", "geometry_format": "full",
            "geojson": {"type": "Feature", "geometry": {"type": "LineString", "coordinates": ["..."]}},
            "steps": ["..."]},
  "fuel_stops": [
    {"name": "Kum N Go #0561", "city": "Springfield", "state": "MO", "address": "US-65 & SR-744",
     "opis_id": "67138", "latitude": 37.209, "longitude": -93.292,
     "route_point_latitude": 37.2088, "route_point_longitude": -93.2919,
     "coordinate_precision": "city_centroid", "mile_marker": 418.1,
     "detour_miles_round_trip": 0.4, "price_per_gallon": 2.899,
     "price_observations": 1, "price_min_usd": 2.899, "price_max_usd": 2.899,
     "gallons_bought": 42.05, "cost_usd": 121.9, "fuel_on_arrival_gallons": 7.95,
     "fuel_after_refueling_gallons": 50.0, "marginal_saving_usd": 0.0},
    {"name": "One9 #1318", "city": "Strafford", "state": "MO", "address": "I-44, Exit 88",
     "opis_id": "71444", "coordinate_precision": "poi", "mile_marker": 428.8,
     "price_per_gallon": 2.9857, "gallons_bought": 1.0, "cost_usd": 2.98,
     "fuel_on_arrival_gallons": 48.68, "marginal_saving_usd": 0.03}
  ],
  "totals": {"stops": 2, "miles_driven_incl_detours": 930.5, "gallons_purchased": 43.05,
             "gallons_consumed": 93.05, "fuel_cost_usd": 124.88, "en_route_spend_usd": 124.88,
             "consumption_cost_usd": 269.92, "total_fuel_cost_usd": 269.92, "cost_per_mile_usd": 0.2901,
             "unit_price_usd_per_gallon": 2.9008, "fuel_remaining_on_arrival_gallons": 0.0,
             "fillup_baseline_spend_usd": 125.85, "fillup_baseline_arrival_gallons": 0.32,
             "baseline_leftover_credit_usd": 0.94, "leftover_credit_usd": 0.0,
             "savings_vs_fillup_usd": 0.03, "savings_vs_fillup_pct": 0.0,
             "spend_saving_vs_fillup_usd": 0.97},
  "alternatives": [
    {"index": 0, "distance_miles": 966.5, "duration_minutes": 1021.0,
     "en_route_spend_usd": 137.13, "stop_count": 3, "is_fastest": true, "is_cheapest_fuel": false, "...": "..."},
    {"index": 1, "distance_miles": 925.4, "duration_minutes": 1038.2,
     "en_route_spend_usd": 124.88, "stop_count": 2, "is_fastest": false, "is_cheapest_fuel": true, "...": "..."}
  ],
  "selected_route_index": 1,
  "meta": {"candidate_stations_considered": 146, "alternatives_considered": 2, "cache": "miss",
           "external_calls": {"geocodes": 2, "routes": 1},
           "price_source": "OPIS dataset supplied with the assignment (observation date and fuel type not specified; treated as USD/gallon)",
           "response_time_ms": 5843}
}
```

Totals reconcile exactly: starting tank (50.0) + purchased (43.05) −
consumed (93.05) = fuel remaining on arrival (0.0). Two cost figures
are reported (each under two names — `fuel_cost_usd`/`en_route_spend_usd`
and `consumption_cost_usd`/`total_fuel_cost_usd`): the en-route spend
(money handed over at stops — $0 on trips the starting tank covers),
and the value of *all* fuel burned over the trip distance at the trip's
weighted-average price paid (or the catalogue mean price when nothing
was purchased), with `cost_per_mile_usd` derived from it. The savings
fields expose the full like-for-like computation: the fill-up baseline
is a true simulation of filling to full at the same stops (detour fuel
included), and both plans' leftover arrival fuel is credited at
`unit_price_usd_per_gallon`. Each stop's `marginal_saving_usd` is the
extra spend if that station were removed (`null` when the plan becomes
infeasible without it), and `route_point_latitude/longitude` give the
route projection point the detour is measured from. `meta` reports the
external calls actually made and discloses the price source, so the
"one routing lookup" claim (alternatives ride in the same provider
request) and the price provenance are checkable in every response.

Each fuel stop carries `coordinate_precision`: `"poi"` when the station
was geocoded to its actual location, `"city_centroid"` when only the
city center is known — centroid stops are approximate (the demo labels
them "approx. location" and shows their detour with ≈), so their detour
is an estimate. Stops also expose price provenance:
`price_observations` with `price_min_usd`/`price_max_usd` show how many
CSV observations the mean price came from. Detours everywhere are
straight-line estimates: twice the perpendicular distance from the
route polyline, with the detour fuel included in the optimizer's cost
model. The demo's corridor slider and the API default agree (5 miles).

**Rate limits.** Route planning is throttled to 30 requests/minute per
anonymous client (scoped DRF throttle; `429` beyond that), autocomplete
to 60/minute, and `/api/health/` is exempt. The API is read-only:
there are no station write endpoints, and DRF permissions default to
authenticated with only the three public endpoints explicitly open.

### `GET /api/geocode-suggest/?q=<text>`

US place autocomplete for the demo, served from a **local place index**
(430 major US cities by population + every station town in the
catalogue, weighted by station count) so common queries need no
upstream call and ranking is deterministic: exact-prefix beats
word-prefix beats fuzzy (edit distance ≤ 2), ties broken by population
— `chic` → Chicago, `dalla` → Dallas TX, `new y` → New York NY,
`springf` → the Springfields by population. Nominatim is consulted only
when the index returns fewer than 3 hits (results merged, local first,
non-US filtered). Responses are
`[{"name", "state", "label", "lat", "lng", "type"}]`, cached 1h;
queries under 3 characters return `[]`. Selecting a suggestion submits
its coordinates plus its label (`start_label`), so no second geocode is
needed and the summary never shows raw coordinates as a name.

### Errors

All errors use a structured envelope
`{"error": {"code", "message", "fields"?, "detail"?}}` — a
machine-readable `code`, a human `message`, per-field messages for
validation failures, and structured `detail` where it helps (the demo
draws the uncovered segment from it):

| Status | Code | Meaning |
|---|---|---|
| `400` | `validation_error` | Invalid parameters (`fields` names each one) |
| `400` | `geocoding_failed` | Place could not be resolved (`detail.field` says which endpoint) |
| `400` | `outside_usa` | Coordinates or geocoded place outside the USA — checked against a bundled US boundary polygon (mainland + AK + HI + PR), so Toronto/Mexico City/Vancouver are rejected, not just far-away points |
| `400` | `same_location` | Start and finish resolve to the same location |
| `422` | `outside_coverage` | Endpoint in the USA but outside the contiguous-US road network (e.g. Honolulu) |
| `422` | `infeasible_route` | A route segment has no station reachable within one tank — segment, gap, suggested range and route geometry included |
| `422` | `routing_failed` | No driving route exists between the points |
| `502` | `upstream_unavailable` | Every routing/geocoding provider unavailable or malformed (detail stays in server logs) |
| `429` | `rate_limited` | 30/min planning, 60/min autocomplete |

Real `422` body (Dallas → Chicago with `range_miles: 50`,
`corridor_miles: 1`):

```json
{"error": {"code": "infeasible_route",
  "message": "No station is reachable between mile 184 and mile 299 — a 115-mile gap. Increase tank range to at least 116 mi, or allow longer detours.",
  "detail": {"uncovered_segment_miles": [184.1, 298.6], "gap_miles": 114.6,
             "suggested_range_miles": 130,
             "hint": "Increase tank range or corridor_miles, or check station coverage along this segment.",
             "route_geojson": {"type": "LineString", "coordinates": ["..."]},
             "route_distance_miles": 925.4}}}
```

### `GET /api/health/`

```json
{"status": "ok", "stations_loaded": 6626, "stations_geocoded": 6582}
```

### `GET /demo/`

Interactive Google Maps-style demo: directions panel with local-index
autocomplete (two-line suggestions, matched-prefix highlight, recent
routes on focus, auto-replan on select), swap with auto-replan, and a
live-GPS origin; vehicle controls (range/mpg/corridor sliders with
numeric entry, starting fuel, arrival reserve, **strategy selector**
(Cheapest / Fewest stops / Balanced with a comparison table),
Range-vs-Tank vehicle input modes,
toggle) wired straight to the API parameters. Any input change after a
plan marks it stale immediately ("Inputs changed — plan again to
update fuel stops", Preview disabled); Clear resets to the empty
planner. Results lead with one hero ("Pay $124.88 at 2 stops"), the
like-for-like savings line, cheapest-fuel vs fastest route cards, a
tank-level chart with refill jumps and price labels, and a "How this
plan was computed" panel (method, candidates, external calls,
reconciliation, price provenance). Stop cards show address, marginal
proof, arrive-empty badges, Skip-stop re-planning and Google Maps
Directions links; map markers, dashed detour connectors and cards
highlight each other. Plans are deep-linkable (`?from=&to=&range=&mpg=&corridor=`)
with Copy link / Copy curl / Download JSON. **Preview drive** preloads
tiles along the route, toasts each fuel stop, and keeps zoom/pan under
your control (manual zoom pauses auto-follow; Re-center resumes it).
Streets is the default layer (satellite/dark in Layers); price labels
hide at low zoom. Responsive down to phone widths.

## How it works

```mermaid
flowchart LR
    A[POST /api/route-fuel/] --> B[Geocode ≤2 lookups: Nominatim → local index → Photon, cached]
    B --> C[Driving route: OSRM → Valhalla fallback, 1 lookup, cached]
    C --> D[Grid index + projection: 6,582 stations → ~150 candidates]
    D --> E[Detour-aware DP optimizer incl. detour fuel]
    E --> F[GeoJSON route + stops + totals + meta]
    G[(OPIS CSV · 8,151 rows)] --> H[load_stations: US filter + mean-price dedupe + offline geocode]
    H --> D
```

**External calls per uncached request: at most 3** (2 geocodes + 1 route
call carrying up to three alternatives), and zero on a cache hit
(~20 ms). Planning itself runs in tens of milliseconds per alternative;
cold latency (1.8–6 s) is dominated by the two free public APIs.
Autocomplete usually makes no external call at all (local index).
Station projection uses a segment bounding-box prefilter, 2.5× faster
than a naive scan on the Seattle → Denver route. Responses support
`geometry: "simplified"` (Douglas-Peucker) — Dallas drops from 787 KB
to 78 KB, Seattle from 1.07 MB to 137 KB — and gzip is enabled.

### Candidate selection

Stations live in an in-memory 0.5° grid index. For a route, only stations
in grid cells the route passes through are projected onto the polyline,
yielding each station's **mile marker** (distance along route) and
**detour** (2 × straight-line perpendicular distance; the fuel for that
detour is charged in the optimizer). Stations beyond the corridor
(default 5 miles one-way, same as the demo slider) are dropped. A 1,300-mile route considers ~112
candidates out of 6,582 routable stations.

### Optimizer (detour-aware DP + continuous refinement)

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
exactly. Drivability constraints fold into both stages:
`min_stop_arrival_gallons` masks DP states that would reach a stop's
pumps below the floor, `min_purchase_gallons` rounds purchases up (or
drops the stop when the route still bridges), and `stop_penalty_usd`
adds a per-stop cost to the DP objective. The test suite verifies the
optimizer against an independent brute-force solver on 300 random cases.
Precision claim, precisely: the stop sequence is optimal on a
0.1-gallon grid under the straight-line detour model; purchases are
refined continuously; centroid stops are labeled approximate.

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

| Route | Distance | Stops | Candidates | En-route spend | Trip fuel cost | Fill-up spend | Like-for-like saved |
|---|---:|---:|---:|---:|---:|---:|---:|
| Dallas → Chicago | 925.4 mi | 2 | 146 | $124.88 | $269.92 ($0.2901/mi) | $125.85 | $0.03 (0.0%) |
| Seattle → Denver | 1,302.8 mi | 6 | 112 | $261.59 | $422.99 ($0.3228/mi) | $383.67 | $2.70 (1.0%) |
| Atlanta → Dallas | 782.6 mi | 1 | 116 | $80.01 | $220.63 ($0.2812/mi) | $81.85 | $0.00 (0.0%) |
| Los Angeles → Phoenix | 372.6 mi | 0 | 33 | $0.00 | $127.28 ($0.3416/mi) | $0.00 | — (one tank) |
| New York → Boston | 213.5 mi | 0 | 36 | $0.00 | $72.93 ($0.3416/mi) | $0.00 | — (one tank) |

Dallas shows both alternatives: the table uses the selected
cheapest-fuel route (925.4 mi, $124.88); the fastest alternative
(966.5 mi, 17 h 1 min) spends $137.13 over 3 stops. Fill-up spend is
the simulated cost of filling to full at the same stops; the
like-for-like saving credits leftover arrival fuel on both plans (see
"Why not greedy?").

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
| OPIS IDs with descriptive conflicts (name/address differ across observations) | 227 |
| Invalid price rows quarantined | 0 in this dataset (counted, never fatal) |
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
   | POI match | 2,241 | The truck stop itself in OpenStreetMap (Nominatim), accepted only within 25 miles of its city centroid **and inside the USA boundary** — 36 cached POI matches fell outside the USA and were rejected to the centroid tier |
   | City centroid | 4,341 | GeoNames centroid of the named town — truck stops sit at interstate exits in/near town, typically within a few miles |
   | Excluded | 44 | No reliable coordinates; stored without coordinates and excluded from routing rather than guessed |

4. Result: **6,582 of 6,626 US stations (99.3%) usable for routing**,
   each carrying its geocode precision and price-observation count
   (mean price plus observed min/max, exposed per stop). The catalogue
   swap is atomic (`transaction.atomic`): a failed reload never leaves
   an empty table. Runtime requests never geocode stations.

## Design decisions & limitations

- **Free, keyless APIs only.** Routing: OSRM first, Valhalla fallback
  (the public OSRM demo server rejects some cloud egress IPs, so the
  fallback keeps planning up when OSRM will not answer from the
  deployment's network). Geocoding: Nominatim first (its coordinates
  stay authoritative), then a strict local place-index match, then
  Photon. All public instances, used within their
  fair-use policies (valid User-Agent, ≤1 req/s Nominatim throttle,
  aggressive caching, one retry with backoff per provider, no bulk
  runtime use). Upstream failures surface as `502` only when every
  provider for that step is down, never as misleading client errors.
  For production traffic, self-host OSRM/Nominatim or use a commercial
  provider — the clients are isolated in
  `fuelroute/services/routing.py`, `geocoding.py` and `upstream.py`.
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
  averaged (see Station data quality). The optimizer is price-source
  agnostic; a live feed would slot into `load_stations`.
- **Coverage is the contiguous US road network.** Endpoints are
  validated against a bundled coarse US boundary (mainland + AK + HI +
  PR polygons): outside-USA points (Toronto, Mexico City, Vancouver…)
  return `400 outside_usa`; US points with no road link to the
  station network (Honolulu, Anchorage…) return
  `422 outside_coverage`.
- **Route alternatives** come from the same single routing lookup
  (OSRM `alternatives=3`, or Valhalla `alternates: 2` on fallback);
  each is optimized locally and the cheapest-fuel one is selected by
  default. Provider times are free-flow (no traffic) and labeled as
  such.
- SQLite + in-memory index suit this scale (6.6k stations); PostGIS would
  be the production upgrade path.

## Tests

```bash
python manage.py test
```

132 tests, fully offline (OSRM/Nominatim/Valhalla/Photon mocked): optimizer
hand-computed cases including detour traps, optimality vs. brute force
on 300 random cases, like-for-like savings (Seattle baseline $383.67,
saving $2.70) and reverse-route consistency, drivable-plan constraints
(min stop arrival / min purchase / stop penalty), partial starting fuel
and arrival reserve (including zero-fuel starts), totals
reconciliation, cache-hit identity, import validation (US filtering,
duplicate-price averaging, invalid-price quarantine, descriptive
conflicts, POI boundary rejection, atomic reload), US boundary
validation (Toronto/Mexico City/Vancouver 400, Honolulu 422 coverage),
local autocomplete ranking (chic/dalla/new y/springf), alternatives
selection, marginal proof, station exclusion, geometry modes, the
structured error envelope, throttle/permission configuration, and
API/upstream error paths. The plain `python manage.py test` command
works on a fresh clone (a throwaway SECRET_KEY is used only under the
test runner). The demo is covered by a 71-check Playwright matrix
(`verify-v9.py` in the assessment workspace): savings, autocomplete,
stale discipline, strategy switching + comparison table,
tank input mode, tight-leg badges, 422 gap highlight, preview-drive zoom,
deep links, alternatives, skip-stop, mobile layout.

## Project layout

```
config/                 Django project (settings, urls)
fuelroute/
  models.py             Station catalogue
  views.py              /api/health/, /api/route-fuel/, /demo/
  serializers.py        request validation
  exceptions.py         unified {"error": ...} envelope
  services/
    planner.py          orchestration + response shaping (alternatives, savings, marginals)
    geocoding.py        Nominatim → local index → Photon (throttled, cached) + boundary validation
    places.py           local US place index for autocomplete + exact geocode matches
    us_boundary.py      bundled coarse US boundary polygons
    routing.py          OSRM → Valhalla fallback, alternatives in one lookup (cached)
    upstream.py         shared upstream HTTP + error handling
    geometry.py         haversine + polyline projection + Douglas-Peucker
    stations.py         grid index + corridor candidates
    optimizer.py        detour-aware DP fuel-stop planner
  management/commands/load_stations.py
  templates/fuelroute/demo.html
  tests/                optimizer / loader / API / upstream tests
data/                   supplied CSV + geocoding artefacts + us_cities.json (place index)
samples/                saved API responses for five routes
docs/demo.jpg           demo screenshot
```
