# Guided route prototype (guide points + OSRM /match)

When a ride starts, the driver app asks the backend for the drop route. The rider was quoted Google's route,
but OSRM's own route can take different roads. The backend (`Domain/Action/UI/Route.hs`, `divergenceGuidePoints`)
adds **guide points** where the two differ, so OSRM follows Google's roads.

This folder runs several ways of picking those guide points (**versions**) on the same quote, and shows the
differences on a map. All logic is in Python. It calls an OSRM server; nothing is mocked.

> **Limits: read first**
> - The OSRM here is **not Disha** (prod). It has no roadblocks, its profile may differ, and its map date differs.
>   The same quote can give a different result on prod. A pass here is a hint, not proof.
> - **v1 matches the backend's logic**; v2-* are proposals. Only v1 has been checked against the backend
>   (parity mode, on the local stack).
> - Quotes made by the **local stack come from OSRM, not Google**, so they rarely differ from the plain route.
>   Use real Google quotes (see below) to test divergence.

## Layout

| Path | What |
|---|---|
| `match_guided.py` | The versions (v1 = backend, v2-1000/500/250/all) and the measurements. CLI and library. |
| `test-ui.py`, `test-ui.html` | Local page: paste a quote, run the versions, compare them on a map. |
| `batch.py` | Many quotes at once (an export, e.g. from ClickHouse): % of trips each version gets right. CLI, and the page's **Batch** mode. |
| `check-quote.py` | For each quote point, the nearest road OSRM knows (finds quotes outside the OSRM map). |
| `osrm/` | Build and run a south India OSRM on port 5002 (`osrm/data`, gitignored). |
| `local-stack/` | Tools that need the local Namma Yatri stack: book test rides with newman, backend parity. |
| `examples/` | Sample data: test trip list, a local-stack quote. |
| `local/` | **Gitignored.** Tokens, prod quotes, logs, ride outputs. |

## Setup

1. **OSRM with south India** (once; ~20 min, ~6 GB):
   ```bash
   osrm/build-south-india.sh
   osrm/run-south-india.sh          # keep running; serves http://localhost:5002
   ```
   Needs `osmium` and `osrm-backend` 5.27 on `PATH` (or `OSMIUM` / `OSRM_BIN`; falls back to the nix store paths).
   `OSRM_DATA` changes where the map is stored.
2. **Python 3** only; no packages. `curl` must be on `PATH`.

## Use

**Page**
```bash
./test-ui.py                         # then open http://localhost:8765
```
Paste a quote, tick the versions, Run. The left panel has the result per version; the right panel picks what is
drawn (Google quote, plain route, each version's output, refused attempt and guide points).

**Terminal**
```bash
./match_guided.py quote.json                                   # all versions, table of results
./match_guided.py quote.json --versions v1,v2-1000 --json out.json
./check-quote.py quote.json                                    # is every point on OSRM's map?
```
Both default to `--osrm http://localhost:5002`.

**Quote formats:** the cached JSON (`{"points":[{"lat","lon"}...],"distance":...}` or that JSON as a string),
`[[lat, lon], ...]`, `lat,lon` lines, or an encoded polyline (5 or 6 digits).

**Batch page**: `http://localhost:8765/batch`
- **New job:** pick an export (ClickHouse `responsePayload` via Metabase .json/.csv, unformatted, or cached quotes), tick
  versions, Run. **Every Google route** of an answer is a test; ★ marks the one the rider app quotes
  (`getEfficientRouteInfo`, distanceWeightage 70 assumed). Alternatives on the same roads as another are dropped.
- **Jobs** are saved by start time in `local/batches/<time>.json` (every route's lines) and `.meta.json` (summary), and
  can be reopened or deleted from the page. The terminal run saves there too:
  `./batch.py local/quotes.json --versions v1,v2-250,v2-all`.
- **Summary**, two views: ★ selected route (what drivers get) and all Google routes (more cases, harder ones).
  **Correct** = the driver's route is within max(50 m, 5 %) of Google's distance, longer or shorter (other roads of the same length are fine); **exact** = 0 m; **fixes** = of the
  routes OSRM alone gets wrong, % the version gets right; **broke** = right without guide points, wrong with them.
- **Routes list:** metres off and why, per version. Click a route: Google + every version on the map; click a
  number: Google + that version only (with its guide points and refused route). ↑/↓ move between routes.

## Getting a real Google quote

The backend caches the quoted route at search for ~1 hour, in Redis under
`Driver:Search:Request:<transactionId>` (`SharedLogic/Ride.hs`, `searchRequestKey`). The transaction id is the
rider's search id (`atlas_app.search_request.id`).

On prod: read-only, exact-key `GET` only (never `KEYS *`), and no `ORDER BY` on large tables. Prefer your own
test searches; **don't select an estimate** (that sends requests to real drivers). Keep quotes in `local/` and
delete them after use: they are real customers' trips.

## Versions

All versions find the **stretches** where Google's route is more than 50 m from OSRM's plain route (ignoring
200 m at each end), then guide OSRM through them. The guided route is refused if it is longer than the quote by
more than max(50 m, 3 %); the driver then gets the plain route.

| Version | Guide points |
|---|---|
| `v1` | Backend logic: one point per stretch (the furthest from the plain route), placed with a /match window of ±200 m. |
| `v2-1000` | /match over the whole stretch (Google's points filled every 20 m); in each part of ≤1000 m, the usable Google point furthest from the plain route. |
| `v2-500`, `v2-250` | Same, parts of ≤500 m / ≤250 m. |
| `v2-all` | Every usable Google point in the stretch (at most 450). |
| `full-250` | v2-250's picking on the **whole route**, not only the stretches: one /match of the entire trip, one usable Google point per ≤250 m part, also where OSRM already follows Google. Catches parallel roads under 50 m apart (service road vs main road, flyover vs the road below). A /match split keeps its pieces (no point within 100 m of the break). More points: bigger requests (see "largest request" on the page) and more chances of a bad snap. |
| `match-all` | **/match as the route, no guide points:** the start, every vertex of Google's polyline, the drop → `/match` with one leg (`waypoints=first;last`); its answer is the driver's route. Over `Max /match points` (99): consecutive calls sharing their end point, joined (Disha's main OSRM takes 100). Any `NoMatch` (a road OSRM can't drive, a split, an unmatchable end) → plain (`match_failed`); then the same length check. No hints, so requests stay small. |
| `match-100`, `match-200`, `match-400` | Same, from Google's route resampled every 100 / 200 / 400 m: fewer points and cheaper, but OSRM routes freely between them. |
| `v3-1` | `v1`, then up to 2 **correction passes** picked the v1 way (furthest point of each stretch still off, /match window). |
| `v3-2` | `v2-1000`, then up to 2 **correction passes** picked the v2 way (stretch /match, 1 Google point per km part). |

In both v3 versions, a correction pass looks only where the guided route is still >50 m off Google, measured against that guided route. New points are kept **leg by leg**: a leg keeps its new points only if it gets ≥20 m closer to Google and not too long; otherwise they're dropped and the leg stays as it was.

**Start and end:** v1 (like the backend) looks for no stretch within 200 m of the trip's start or end. v2/v3 use the **whole trip** by default (`--end-margin 0`, page: Settings → Start/end margin), because a wrong side near pickup or drop is a real error. `--end-margin 200` restores the backend's rule.

/route requests send their coordinates as `polyline6(…)` (about a third of the size of plain text); hints, one of 112 characters per guide point, are most of a long request.

A Google point is **usable** if /match placed it within 15 m with no doubt, anywhere in the stretch (its ends included).
Picks are at least min(200 m, part ÷ 2) apart. A part with no usable point gets none.

## Local stack tools (`local-stack/`)

Need the Namma Yatri backend running locally, and `local/local.env.json` (copy of
`local-stack/local.env.example.json`; newman fills the tokens).

```bash
local-stack/test-trips.sh                                # 10 Bangalore trips: book, read the quote, ask the backend
local-stack/test-trips.sh -f examples/match-trips.txt
local-stack/find-ride.sh                                 # the ride in progress and its cached quote
local-stack/plot-route.py local/cached-route.json         # old single-route map (backend v1 logic)
```
The page's **Book a local ride** mode does the same and checks v1 against the backend's answer.
These use the stack's OSRM (5001), which only covers lat 12.90–13.00, lon 77.55–77.65 (2024 map).
