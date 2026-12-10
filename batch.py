#!/usr/bin/env python3
"""Run guide-point versions over many quotes and report how often each one gives the driver Google's route.

    ./batch.py local/quotes.csv                                  # all versions, summary table
    ./batch.py local/quotes.jsonl --versions v1,v2-250,v2-all --limit 200 --workers 4 --out local/batch.json

Input: an export of quotes, in any of these shapes:
  - CSV / TSV with a header (ClickHouse CSVWithNames / TSVWithNames), one quote per row;
  - JSON lines (ClickHouse JSONEachRow), or a JSON array of rows;
  - one bare quote per line (the cached JSON as Redis holds it).
In each row, the quote is the first column whose value parses as one: a cached-route JSON (possibly as a string),
Google's raw Directions answer as ClickHouse logs it (its first route is used), [[lat,lon],...] or a polyline. The id is the first column named like id / transaction_id / key, else the row number.
Quotes are customers' trips: keep the file and the results in local/ (gitignored) and delete them after use.

"Correct" = the route the driver gets (guided, or plain when guiding is refused) is within max(50 m, 5 % of
Google's distance) of Google's distance, longer or shorter. Taking other roads of about the same length is fine.
"""
import argparse
import csv
import io
import json
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import match_guided as proto

ID_NAMES = ("entityid", "entity_id", "id", "transaction_id", "transactionid", "search_id", "searchid", "search_request_id", "key", "ride_id")
DISHA_URL_LIMIT = 8 * 1024     # Disha's routing proxy: nginx's default request-line buffer
OUTSIDE_MAP_METERS = 300       # OSRM's route starts or ends further than this from the quote: not on this map


# ---------- reading the export ----------

DUPLICATE_SHARE = 0.10         # an alternative with less than this share >50 m from a kept route is a duplicate


def _seconds(v):
    if isinstance(v, dict):
        return v.get("value")
    if isinstance(v, str) and v.endswith("s"):
        try:
            return float(v[:-1])
        except ValueError:
            return None
    return v if isinstance(v, (int, float)) else None


def google_routes(data):
    """Every route in Google's raw Directions answer, as logged in ClickHouse
    (atlas_kafka.external_api_call_logs.responsePayload): [(points, distance, duration)].
    advancedDirectionsAPI (Routes API: polyline.encodedPolyline, distanceMeters, duration "123s") or directions
    (legs[].steps[].polyline.points, legs[].distance.value). Same decoding as the dashboard's estimated route
    (RideEstimatedRoute.hs). [] if it is not one."""
    routes = data.get("routes") if isinstance(data, dict) else None
    if not routes or not isinstance(routes, list):
        return []
    out = []
    for r in routes:
        if not isinstance(r, dict):
            continue
        pts = []
        enc = r["polyline"].get("encodedPolyline") if isinstance(r.get("polyline"), dict) else None
        if enc:
            pts = proto.decode_polyline(enc, 5)
        else:
            for leg in r.get("legs") or []:
                for step in leg.get("steps") or []:
                    poly = step.get("polyline") or {}
                    piece = proto.decode_polyline(poly.get("points") or poly.get("encodedPolyline") or "", 5)
                    pts += piece[1:] if pts and piece and piece[0] == pts[-1] else piece
        if r.get("distanceMeters") is not None:
            distance = r["distanceMeters"]
        else:
            distance = sum((leg.get("distance") or {}).get("value") or 0 for leg in r.get("legs") or []) or None
        duration = _seconds(r.get("duration"))
        if duration is None and r.get("legs"):
            duration = sum(_seconds(leg.get("duration")) or 0 for leg in r["legs"]) or None
        if len(pts) >= 2:
            out.append((pts, distance, duration))
    return out


def google_route(data):
    """(points, distance) of Google's first route, or None."""
    routes = google_routes(data)
    return (routes[0][0], routes[0][1]) if routes else None


def _duplicate_of(pts, kept):
    """The index of a kept route on (almost) the same roads as this one, or None. kept: [(index, points)]."""
    sample = proto.samples(pts, 50, 0)
    for j, other in kept:
        if not sample:
            continue
        far = sum(1 for p, _ in sample if proto.meters_to_line(other, p) > proto.DIVERGENCE_METERS)
        if far < DUPLICATE_SHARE * len(sample):
            return j
    return None


def _quote_from(value):
    """[(points, distance, duration)] if value is a quote (every route of Google's raw answer, or one cached
    quote), else []."""
    if isinstance(value, str) and value.lstrip()[:1] == "{" and '"routes"' in value[:2000]:
        try:
            routes = google_routes(json.loads(value))
            if routes:
                return routes
        except (json.JSONDecodeError, ValueError, IndexError, TypeError, AttributeError):
            pass
    if isinstance(value, dict) and "routes" in value:
        return google_routes(value)
    if isinstance(value, (dict, list)):
        value = json.dumps(value)
    if not isinstance(value, str):
        return []
    text = value.strip()
    if len(text) < 20:
        return []
    try:
        pts, distance = proto.parse_quote(text)
    except (ValueError, KeyError, TypeError, IndexError):
        return []
    return [(pts, distance, None)] if len(pts) >= 2 else []


def _row_quote(row, number):
    """(id, [(points, distance, duration)]) from one row (a dict); [] if none."""
    keys = {k.lower(): k for k in row if isinstance(k, str)}
    rid = next((str(row[keys[n]]) for n in ID_NAMES if n in keys and row[keys[n]] not in (None, "")), str(number))
    # never the id columns (a UUID also decodes as a short "polyline"), and JSON values before plain text
    values = [v for k, v in row.items() if not (isinstance(k, str) and k.lower() in ID_NAMES)]
    values.sort(key=lambda v: 0 if isinstance(v, (dict, list)) or (isinstance(v, str) and v.lstrip()[:1] in "{[") else 1)
    for value in values:
        routes = _quote_from(value)
        if routes:
            return rid, routes
    return rid, []


DEFAULT_DISTANCE_WEIGHT = 70    # rider_config.distance_weightage: the spec's default; check the city's real value


def picked_route(routes, distance_weight=DEFAULT_DISTANCE_WEIGHT):
    """Which of Google's routes the rider app keeps for the ride (its fare and the navigation quote), as
    getEfficientRouteInfo (shared-kernel Maps/Utils.hs) does: each route scores
    distance_weight x (shortest distance / its distance) + (100 - distance_weight) x (fastest time / its time),
    the highest wins (the first on a tie); a route with no distance or time scores 0.
    routes: [(points, distance, duration)]. Not modelled: the toll filter applied first when tolls must be used."""
    ds = [d for _, d, _ in routes if d]
    ts = [t for _, _, t in routes if t]
    if not ds or not ts:
        return 0
    min_d, min_t = min(ds), min(ts)
    scores = [(min_d / d) * distance_weight + (min_t / t) * (100 - distance_weight) if d and t else 0
              for _, d, t in routes]
    return scores.index(max(scores))


def load(text, distance_weight=DEFAULT_DISTANCE_WEIGHT, only_picked=False):
    """[(id, points, distance, meta)] and [(id, why)] for rows that hold no quote. Every route of a Google
    answer is a test: id "<search>#<n>", meta {search, route, of, picked, googleSeconds}. An alternative on
    (almost) the same roads as an earlier one is skipped. picked: the route the rider app keeps (see picked_route);
    if it is skipped as the same roads as an earlier route, that route is marked instead.
    only_picked: keep just that route of each search."""
    text = text.lstrip("﻿").strip()
    rows = []
    if not text:
        return [], []
    if text[0] == "[":
        try:
            data = json.loads(text)
            if data and isinstance(data[0], dict) and not {"lat", "lon"} <= set(data[0]):
                rows = [(r, i + 1) for i, r in enumerate(data)]
            else:
                rows = [({"quote": text}, 1)]          # a single [[lat,lon],...] quote
        except json.JSONDecodeError:
            pass
    if not rows:
        lines = [l for l in text.splitlines() if l.strip()]
        if all(l.lstrip()[:1] in "{\"" for l in lines[:5]):
            for i, l in enumerate(lines):
                try:
                    v = json.loads(l)
                except json.JSONDecodeError:
                    v = l
                # a bare cached quote per line, or a row object
                rows.append(((v if isinstance(v, dict) and not ("points" in v or "coordinates" in v) else {"quote": v}), i + 1))
        else:
            header = lines[0] if lines else ""
            delimiter = max("\t,;|", key=header.count)     # the header has no quotes, so count its separators
            csv.field_size_limit(sys.maxsize)
            reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
            rows = [(r, i + 1) for i, r in enumerate(reader)]
    quotes, skipped = [], []
    for row, n in rows:
        rid, routes = _row_quote(row, n)
        if not routes:
            skipped.append((rid, "no column holds a quote"))
            continue
        pick = picked_route(routes, distance_weight)
        kept, same_as = [], {}
        for k, (pts, distance, _) in enumerate(routes):
            twin = _duplicate_of(pts, [(j, routes[j][0]) for j in kept])
            if twin is not None:
                same_as[k] = twin
                skipped.append((f"{rid}#{k + 1}", "same roads as another of its routes"))
                continue
            kept.append(k)
        pick = same_as.get(pick, pick)
        for k in kept:
            if only_picked and k != pick:
                continue
            pts, distance, seconds = routes[k]
            meta = {"search": rid, "route": k + 1, "of": len(routes), "picked": k == pick, "googleSeconds": seconds}
            quotes.append((rid if len(routes) == 1 else f"{rid}#{k + 1}", pts, distance, meta))
    return quotes, skipped


# ---------- running ----------

def _one(rid, quoted, distance, versions, base, settings, meta=None):
    """Every version on one quote, cut down to the numbers the summary needs."""
    started = time.time()
    results = proto.run_all(versions, base, quoted, quote_meters=distance, **settings)
    margin = settings.get("end_margin", proto.DEFAULT_V2_END_MARGIN)
    first = results[0] if results else {}
    plain_line = first.get("plainLine") or []
    meta = meta or {"search": rid, "route": 1, "of": 1}
    row = {"id": rid, **meta, "points": len(quoted), "quote": round(first.get("quote") or proto.cumulative(quoted)[-1]),
           "ms": round((time.time() - started) * 1000), "versions": {}}
    r5 = lambda line: [[round(a, 5), round(b, 5)] for a, b in line]
    row["geo"] = {"quoted": r5(quoted), "plain": r5(plain_line), "versions": {}}
    if not plain_line:
        row["skipped"] = f"no plain route ({first.get('reason', 'OSRM error')})"
        return row
    if max(proto.meters_between(plain_line[0], quoted[0]), proto.meters_between(plain_line[-1], quoted[-1])) > OUTSIDE_MAP_METERS:
        row["skipped"] = "outside this OSRM's map"
        return row
    pm = proto.measure(quoted, plain_line, margin)
    row["allowedOff"] = round(allowed_off(row["quote"], settings.get("extra_share", proto.DEFAULT_EXTRA_SHARE)))
    row["plain"] = {"distance": round(first["plainDistance"]), "quoteOff": pm["quoteOff"], "routeOff": pm["routeOff"]}
    for r in results:
        m = r.get("measure") or {}
        route_calls = [c for c in r["calls"] if c["kind"] in ("route", "matchroute")]
        row["versions"][r["version"]] = {
            "decision": r["decision"], "reason": r["reason"], "outcome": outcome(r),
            "distance": round(r["distance"]) if r.get("distance") is not None else None,
            "quoteOff": m.get("quoteOff"), "routeOff": m.get("routeOff"),
            "guides": len(r["guides"]), "calls": len(r["calls"]), "osrmMs": r["osrmMs"],
            # why it ended as it did: the refused guided route's length, and the stretches found / dropped
            "guided": round(r["guidedDistance"]) if r.get("guidedDistance") is not None else None,
            "allowed": round(r["allowedExtra"]), "stretches": len(r["stretches"]),
            "dropped": sum(1 for st in r["stretches"] if st.get("dropped")),
            "droppedWhy": [{"from": round(st["start"]), "to": round(st["end"]), "why": st["dropped"]}
                           for st in r["stretches"] if st.get("dropped")],
            "problem": (r["problems"] or [None])[0],
            "maxRouteUrl": max((c["urlChars"] for c in route_calls), default=0),
        }
        row["geo"]["versions"][r["version"]] = {
            "line": r5(r.get("line") or []),
            "refused": r5(r.get("guidedLine") or []) if r["decision"] != "GUIDED" else [],
            "guides": [{"p": [round(g["point"][0], 5), round(g["point"][1], 5)], "road": g.get("road"), "along": g.get("along")}
                       for g in r["guides"] if g],
        }
    return score_row(row)


class Job:
    """One batch run, in a background thread; the page polls status()."""

    def __init__(self, quotes, versions, base, settings, workers, out_path=None, jobs_dir=None, source=""):
        self.quotes, self.versions, self.base, self.settings = quotes, versions, base, settings
        self.workers, self.out_path, self.jobs_dir, self.source = max(1, workers), out_path, jobs_dir, source
        self.id = time.strftime("%Y%m%d-%H%M%S")
        self.rows, self.errors, self.state, self.stop_asked = [], [], "running", False
        self.started, self.finished = time.time(), None
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        with ThreadPoolExecutor(self.workers) as pool:
            pending = {}
            it = iter(self.quotes)
            def feed():
                for rid, pts, dist, meta in it:
                    if self.stop_asked:
                        return
                    pending[pool.submit(_one, rid, pts, dist, self.versions, self.base, self.settings, meta)] = (rid, meta)
                    if len(pending) >= self.workers * 2:
                        return
            feed()
            while pending:
                done = next(as_completed(list(pending)))
                rid, meta = pending.pop(done)
                try:
                    row = done.result()
                except Exception as e:  # one bad quote doesn't stop the batch
                    row = {"id": rid, **meta, "skipped": f"error: {type(e).__name__}: {e}", "versions": {}}
                with self.lock:
                    self.rows.append(row)
                feed()
        self.state = "stopped" if self.stop_asked else "done"
        self.finished = time.time()
        full = self.status(rows=True, geo=True)
        if self.out_path:
            Path(self.out_path).write_text(json.dumps(full))
        if self.jobs_dir:
            save_job(self.jobs_dir, full)

    def stop(self):
        self.stop_asked = True

    def status(self, rows=False, geo=False):
        with self.lock:
            done = list(self.rows)
        out = {"id": self.id, "source": self.source, "versions": self.versions, "osrm": self.base,
               "settings": self.settings, "workers": self.workers,
               "startedAt": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.started)),
               "state": self.state, "done": len(done), "total": len(self.quotes),
               "seconds": round((self.finished or time.time()) - self.started),
               "summary": summarise(done, self.versions),
               "summaryPicked": summarise([r for r in done if r.get("picked")], self.versions),
               "pick": getattr(self, "pick", None),
               "searches": len({q[3]["search"] for q in self.quotes})}
        if rows:
            out["rows"] = done if geo else [{k: v for k, v in r.items() if k != "geo"} for r in done]
        return out

    def geo(self, rid):
        with self.lock:
            return next((r for r in self.rows if r["id"] == rid), None)


# ---------- saved jobs (local/batches: <id>.json with every line, <id>.meta.json with the summary) ----------

def save_job(jobs_dir, full):
    d = Path(jobs_dir)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{full['id']}.json").write_text(json.dumps(full))
    (d / f"{full['id']}.meta.json").write_text(json.dumps({k: v for k, v in full.items() if k != "rows"}))


def list_jobs(jobs_dir):
    d = Path(jobs_dir)
    out = []
    for f in sorted(d.glob("*.meta.json"), reverse=True) if d.exists() else []:
        try:
            out.append(json.loads(f.read_text()))
        except (OSError, json.JSONDecodeError):
            continue
    return out


def load_job(jobs_dir, job_id):
    f = Path(jobs_dir) / f"{Path(job_id).name}.json"
    if not f.exists():
        raise FileNotFoundError(f"no saved job {job_id}")
    job = json.loads(f.read_text())
    rows = job.get("rows") or []
    if any(r.get("rule") != RULE for r in rows if not r.get("skipped")):
        # saved with an older correct/wrong rule: score again from the saved lines
        for r in rows:
            score_row(r)
        job["summary"] = summarise(rows, job["versions"])
        if any(r.get("picked") for r in rows):
            job["summaryPicked"] = summarise([r for r in rows if r.get("picked")], job["versions"])
        job["rescored"] = True
        meta = Path(jobs_dir) / f"{Path(job_id).name}.meta.json"
        try:   # keep the jobs list in step with the new rule
            m = json.loads(meta.read_text())
            m["summary"] = job["summary"]
            meta.write_text(json.dumps(m))
        except (OSError, json.JSONDecodeError):
            pass
    return job


def delete_job(jobs_dir, job_id):
    for suffix in (".json", ".meta.json", ".notes.json"):
        (Path(jobs_dir) / f"{Path(job_id).name}{suffix}").unlink(missing_ok=True)


# ---------- notes per quote (local/batches/<id>.notes.json: {route id: note}) ----------

def load_notes(jobs_dir, job_id):
    f = Path(jobs_dir) / f"{Path(job_id).name}.notes.json"
    try:
        return json.loads(f.read_text()) if f.exists() else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_note(jobs_dir, job_id, rid, note):
    """Set (or, with an empty note, remove) one quote's note; returns every note of the job."""
    notes = load_notes(jobs_dir, job_id)
    note = (note or "").strip()
    if note:
        notes[str(rid)] = note
    else:
        notes.pop(str(rid), None)
    d = Path(jobs_dir)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f"{Path(job_id).name}.notes.json.tmp"
    tmp.write_text(json.dumps(notes, ensure_ascii=False, indent=1))
    tmp.replace(d / f"{Path(job_id).name}.notes.json")
    return notes


def _pct(n, d):
    return round(100 * n / d, 1) if d else None


def _q(values, q):
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


def allowed_off(quote_meters, share=proto.DEFAULT_EXTRA_SHARE):
    """The length check's allowance, max(50 m, share x the trip); also the metres off (each way) still counted
    as correct."""
    return max(proto.EXTRA_METERS, share * quote_meters)


def outcome(result):
    """approved: the guided route was used. rejected: one was built but refused (too long, or OSRM refused the
    points). not needed: no stretch differs from Google. no points: stretches differ but no guide point usable."""
    if result["decision"] == "GUIDED":
        return "approved"
    return {"follows_quote": "not needed", "no_usable_guide_points": "no points"}.get(result["reason"], "rejected")


# ---------- correct / wrong ----------
# A route is WRONG only if its length is off Google's distance (longer or shorter) by more than max(50 m, share).
# A different road of about the same length is fine. "Off Google" metres (quoteOff/routeOff) are kept as info only.
RULE = 4                   # bump when the rule changes, so saved jobs are re-scored when opened


def score_row(row):
    """Mark the plain route and each version's route (the one the driver gets) correct or wrong."""
    if row.get("skipped") or "plain" not in row:
        return row
    quote, allowed = row["quote"], row["allowedOff"]

    def mark(item):
        item["lengthOff"] = None if item.get("distance") is None else round(item["distance"] - quote)
        item.pop("loop", None); item.pop("refusedLoop", None)
        item["ok"] = item["lengthOff"] is not None and abs(item["lengthOff"]) <= allowed
        item["why"] = None if item["ok"] else ("no route" if item["lengthOff"] is None else
            f"{'longer' if item['lengthOff'] > 0 else 'shorter'} than Google by {abs(item['lengthOff'])} m (max {allowed})")
    mark(row["plain"])
    for item in row.get("versions", {}).values():
        mark(item)
    row["rule"] = RULE
    return row


def is_ok(item, allowed):
    return bool(item.get("ok"))


def summarise(rows, versions):
    used = [r for r in rows if not r.get("skipped")]
    out = {"quotes": len(rows), "used": len(used), "skipped": len(rows) - len(used),
           "skippedWhy": {}, "versions": {}}
    for r in rows:
        if r.get("skipped"):
            why = r["skipped"].split(":")[0] if r["skipped"].startswith("error") else r["skipped"]
            out["skippedWhy"][why] = out["skippedWhy"].get(why, 0) + 1

    def block(pairs):
        """pairs: (result, allowed metres off)"""
        items = [i for i, _ in pairs]
        n = len(items)
        off = [i["quoteOff"] + i["routeOff"] for i in items if i.get("quoteOff") is not None]
        ok = sum(1 for i, q in pairs if is_ok(i, q))
        exact = sum(1 for i in items if i.get("quoteOff") == 0 and i.get("routeOff") == 0)
        return {"n": n, "correct": _pct(ok, n), "exact": _pct(exact, n),
                "offMedian": _q(off, .5), "offP90": _q(off, .9)}

    # an imported job without its own plain route only knows it where some logic fell back: score plain on those
    known = [r for r in used if not r["plain"].get("unknown")]
    out["plain"] = block([(r["plain"], r["allowedOff"]) for r in known])
    out["plainKnown"] = len(known)
    diverging = [r for r in known if not is_ok(r["plain"], r["allowedOff"])]
    out["plainWrong"] = len(diverging)
    for v in versions:
        pairs = [(r["versions"][v], r["allowedOff"]) for r in used if v in r["versions"]]
        items = [i for i, _ in pairs]
        b = block(pairs)
        reasons = {}
        for i in items:
            reasons[i["reason"]] = reasons.get(i["reason"], 0) + 1
        ms = [i["osrmMs"] for i in items]
        # among the trips where the plain route is wrong: how many does this version fix?
        fixed = [(r["versions"][v], r["allowedOff"]) for r in diverging if v in r["versions"]]
        fb = block(fixed)
        # trips the plain route got right but this version got wrong
        broke = sum(1 for r in known if v in r["versions"] and r not in diverging and not is_ok(r["versions"][v], r["allowedOff"]))
        outcomes = {}
        for i in items:
            o = i.get("outcome") or outcome(i)
            outcomes[o] = outcomes.get(o, 0) + 1
        b.update(guided=_pct(sum(1 for i in items if i["decision"] == "GUIDED"), len(items)),
                 outcomes={k: _pct(c, len(items)) for k, c in outcomes.items()},
                 reasons=reasons, fixedOfWrong=fb["correct"], broke=broke,
                 msMedian=_q(ms, .5), msP90=_q(ms, .9),
                 over8kb=_pct(sum(1 for i in items if i["maxRouteUrl"] > DISHA_URL_LIMIT), len(items)),
                 maxUrlKb=round(max((i["maxRouteUrl"] for i in items), default=0) / 1024, 1),
                 guidesMedian=_q([i["guides"] for i in items], .5))
        out["versions"][v] = b
    return out


# ---------- importing a Disha Navigation Testing job ----------

_DISHA_PLAIN_TRACE = {"match-all", "match-splice", "match-splice-enh"}


def _spread(items, cap):
    """Disha's _spread_points: `cap` points evenly across `items`, both ends kept."""
    n = len(items)
    return items if cap <= 1 or n <= cap else [items[round(i * (n - 1) / (cap - 1))] for i in range(cap)]


def import_disha(texts, name, jobs_dir, extra_share=proto.DEFAULT_EXTRA_SHARE):
    """A job from Disha's own results (GET /api/navsim/jobs/<job>/results, saved as JSON; several pages may be given),
    so Disha's routes are drawn and scored here exactly as Disha's OSRM built them (nothing is re-run).
    Each logic's polyline is the route the driver gets (a PLAIN verdict carries the plain line); refused guided
    routes are not stored by Disha, so none is drawn. Scored with this page's length rule; Disha's own overlap,
    U-turn count and reason are kept in each version's problem text."""
    rows_in, seen = [], set()
    for text in texts:
        text = text.lstrip("\ufeff")
        data = json.loads(text) if text.lstrip()[:1] in "{[" else _disha_csv_rows(text)
        for r in (data.get("rows") if isinstance(data, dict) else data) or []:
            key = (r.get("call_id"), r.get("txn_id"), r.get("route_index"))
            if key not in seen:
                seen.add(key)
                rows_in.append(r)
    if not rows_in:
        raise ValueError("no rows found: use the job's 'Download CSV', or the JSON of /api/navsim/jobs/<job>/results")
    poly = lambda t: proto.decode_polyline(t, 5) if t else []
    versions, rows = [], []
    for r in rows_in:
        strat = r.get("strategies") or {}
        for v in strat:
            if v != "plain" and v not in versions:
                versions.append(v)
        search = str(r.get("txn_id") or r.get("call_id"))
        of = r.get("routes_offered") or 1
        k = (r.get("route_index") or 0) + 1
        quoted = poly(r.get("google_polyline"))
        quote = round(r.get("quoted_meters") or (proto.cumulative(quoted)[-1] if len(quoted) > 1 else 0))
        row = {"id": search if of <= 1 else f"{search}#{k}", "search": search, "route": k, "of": of, "picked": True,
               "callId": r.get("call_id"), "points": len(quoted), "quote": quote, "ms": 0, "versions": {},
               "createdAt": r.get("created_at"),
               "geo": {"quoted": [[round(a, 5), round(b, 5)] for a, b in quoted], "plain": [], "versions": {}}}
        # a job may not run "plain" itself; any logic that fell back carries the plain route as its answer
        p = strat.get("plain") or next((x for x in strat.values() if x.get("status") == "ok" and x.get("decision") == "PLAIN"
                                        and x.get("distance_m") is not None and x.get("polyline")), {})
        if not quoted:
            row["skipped"] = "no Google line in the Disha row"
            rows.append(row)
            continue
        row["geo"]["plain"] = [[round(a, 5), round(b, 5)] for a, b in poly(p.get("polyline"))]
        row["allowedOff"] = round(allowed_off(quote, extra_share))
        row["plain"] = {"distance": None if p.get("distance_m") is None else round(p["distance_m"]),
                        "quoteOff": _r(p.get("quote_off_m")), "routeOff": _r(p.get("route_off_m")),
                        "unknown": not p}
        for v, x in strat.items():
            if v == "plain":
                continue
            failed = x.get("status") == "error"
            note = (f"Disha: {x.get('reason') or '-'}"
                    + (f" · overlap {round(100 * x['overlap'])} %" if x.get("overlap") is not None else "")
                    + (f" · {x['uturns']} reversal(s)" if x.get("uturns") else "")
                    + (f" · {x['error']}" if x.get("error") else ""))
            row["versions"][v] = {
                "decision": "ERROR" if failed else (x.get("decision") or "PLAIN"), "reason": x.get("reason") or "",
                "outcome": "rejected", "distance": None if failed or x.get("distance_m") is None else round(x["distance_m"]),
                "quoteOff": _r(x.get("quote_off_m")), "routeOff": _r(x.get("route_off_m")),
                "guides": x.get("guide_points") or 0, "calls": x.get("osrm_calls") or 0, "osrmMs": 0,
                "guided": None, "allowed": row["allowedOff"], "stretches": 0, "dropped": 0, "droppedWhy": [],
                "problem": note, "maxRouteUrl": 0, "dishaOverlap": x.get("overlap"), "dishaUturns": x.get("uturns"),
                # Disha's deviation checks (results JSON of newer jobs; the CSV does not carry them)
                "dishaLoop": x.get("loop_backtrack_m"), "longDetour": _bool(x.get("long_detour")),
                "worstRun": x.get("worst_run_m"), "worstRunAt": x.get("worst_run_at_m"),
                "startCover": x.get("start_leg_cover"), "endCover": x.get("end_leg_cover"),
                "matchCalls": x.get("match_calls"), "altRoute": x.get("alt_route_index"),
                # Disha's newer loop checks (results JSON of jobs run after 9 Dec)
                "loopSuspect": _bool(x.get("loop_suspect")), "loopUnacceptable": _bool(x.get("loop_unacceptable")),
                "reversedM": x.get("reversed_m"), "detourSpikes": x.get("detour_spikes"),
                "detourWorst": x.get("detour_worst_m"), "detourAt": x.get("detour_at_m"),
                "misSnapped": x.get("mis_snapped"), "extraUturns": x.get("extra_uturns")}
            row["versions"][v]["outcome"] = outcome(row["versions"][v])
            # newer Disha jobs (results JSON only, not the CSV): the match it rejected, and where the match struggled
            cand = poly(x.get("candidate_polyline")) if x.get("candidate_polyline") and x.get("decision") != "GUIDED" else []
            if cand and x.get("candidate_distance_m") is not None:
                row["versions"][v]["guided"] = round(x["candidate_distance_m"])
            if x.get("match_confidence") is not None:
                row["versions"][v]["match"] = {k: x.get(f) for k, f in (
                    ("confidence", "match_confidence"), ("dropped", "match_dropped"), ("snapMax", "snap_max_m"),
                    ("snapIdx", "snap_max_idx"), ("altsMax", "alts_max"), ("altsIdx", "alts_max_idx"))}
                # the indexes count the points Disha SENT; only logics that send Google's own points (cut evenly to 400)
                # can be mapped back to a place — trim / mingap / rdp send other sets
                if v in _DISHA_PLAIN_TRACE:
                    sent = _spread(quoted, 400)
                    for k in ("snap", "alts"):
                        i = row["versions"][v]["match"][k + "Idx"]
                        row["versions"][v]["match"][k + "At"] = ([round(sent[i][0], 5), round(sent[i][1], 5)]
                                                                 if i is not None and 0 <= i < len(sent) else None)
            row["geo"]["versions"][v] = {
                "line": [[round(a, 5), round(b, 5)] for a, b in poly(x.get("polyline"))],
                "refused": [[round(a, 5), round(b, 5)] for a, b in cand],
                "guides": [{"p": [round(g[0], 5), round(g[1], 5)], "road": "", "along": None} for g in x.get("guide_geo") or []]}
        rows.append(score_row(row))
    job_id = time.strftime("%Y%m%d-%H%M%S")
    full = {"id": job_id, "source": f"Disha import: {name}", "versions": versions, "osrm": "Disha (imported, not re-run)",
            "settings": {"extra_share": extra_share, "imported": "disha"}, "workers": 0,
            "startedAt": time.strftime("%Y-%m-%d %H:%M:%S"), "state": "done", "done": len(rows), "total": len(rows),
            "seconds": 0, "summary": summarise(rows, versions), "summaryPicked": None,
            "pick": {"onlyPicked": True, "distanceWeight": "Disha's"},
            "searches": len({r["search"] for r in rows}), "rows": rows}
    save_job(jobs_dir, full)
    return full


_DISHA_NUM = {"distance_m", "duration_s", "overlap", "quote_off_m", "route_off_m", "quoted_meters", "quoted_seconds",
              "loop_backtrack_m", "worst_run_m", "worst_run_at_m", "start_leg_cover", "end_leg_cover",
              "reversed_m", "detour_worst_m", "detour_extra_m", "detour_at_m", "frechet_m"}
_DISHA_INT = {"uturns", "guide_points", "hinted_guide_points", "remaining_divergences", "osrm_calls", "route_index",
              "routes_offered", "quote_points", "match_calls", "alt_route_index",
              "detour_spikes", "mis_snapped", "extra_uturns"}


def _disha_cell(col, v):
    if v in (None, ""):
        return None
    try:
        return float(v) if col in _DISHA_NUM else int(float(v)) if col in _DISHA_INT else v
    except ValueError:
        return v


def _disha_csv_rows(text):
    """The job's 'Download CSV' (navsim_run.write_csv): one row per quote, "<logic>.<column>" side by side and
    "<logic>.polyline" at the end; the same shape as the results API, minus the guide points' positions."""
    csv.field_size_limit(sys.maxsize)
    out = []
    for rec in csv.DictReader(io.StringIO(text)):
        row, strat = {}, {}
        for col, v in rec.items():
            if col is None:
                continue
            logic, dot, field = col.partition(".")
            if dot and col != "google_polyline":
                strat.setdefault(logic, {})[field] = _disha_cell(field, v)
            else:
                row[col] = _disha_cell(col, v)
        row["strategies"] = strat
        out.append(row)
    return out


def _bool(v):
    """long_detour: a JSON bool, or "True"/"False" text from a CSV."""
    if v is None or isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("true", "1", "yes")


def _r(x):
    return None if x is None else round(x)


# ---------- CLI ----------

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file")
    ap.add_argument("--versions", default="v1,v2-500,v2-250,v2-all")
    ap.add_argument("--osrm", default="http://localhost:5002")
    ap.add_argument("--limit", type=int, default=0, help="only the first N quotes (0 = all)")
    ap.add_argument("--workers", type=int, default=4, help="quotes run at the same time")
    ap.add_argument("--spacing", type=float, default=40)
    ap.add_argument("--max-match", type=int, default=proto.MAX_MATCH_POINTS)
    ap.add_argument("--end-margin", type=float, default=proto.DEFAULT_V2_END_MARGIN)
    ap.add_argument("--extra-share", type=float, default=proto.DEFAULT_EXTRA_SHARE * 100,
                    help="%% a guided route may be longer than Google's (or 50 m, whichever is more); default 5")
    ap.add_argument("--distance-weight", type=float, default=DEFAULT_DISTANCE_WEIGHT,
                    help="rider_config.distance_weightage, to find the route the rider app keeps (default 70)")
    ap.add_argument("--only-picked", action="store_true", help="test only the route the rider app keeps, per search")
    ap.add_argument("--out", help="also write every row and the summary to this file (keep it in local/)")
    ap.add_argument("--jobs-dir", default=str(Path(__file__).resolve().parent / "local" / "batches"),
                    help="where jobs are saved for the batch page (default local/batches)")
    a = ap.parse_args()
    versions = [v for v in a.versions.split(",") if v in proto.VERSIONS]
    quotes, skipped = load(Path(a.file).read_text(errors="replace"), a.distance_weight, a.only_picked)
    if a.limit:
        quotes = quotes[:a.limit]
    print(f"{len(quotes)} routes" + (f", {len(skipped)} skipped while reading" if skipped else "") + f", OSRM {a.osrm}")
    settings = {"spacing": a.spacing, "max_match": a.max_match, "end_margin": a.end_margin, "extra_share": a.extra_share / 100}
    job = Job(quotes, versions, a.osrm, settings, a.workers, a.out, a.jobs_dir, Path(a.file).name)
    job.pick = {"distanceWeight": a.distance_weight, "onlyPicked": a.only_picked}
    while job.thread.is_alive():
        s = job.status()
        print(f"\r  {s['done']}/{s['total']} quotes, {s['seconds']} s", end="", flush=True)
        job.thread.join(2)
    s = job.status()
    print(f"\r  {s['done']}/{s['total']} quotes, {s['seconds']} s")
    print(f"\n{len(job.quotes)} Google routes from {s['searches']} searches")
    print_summary(s["summary"])


def print_summary(s):
    print(f"\n{s['used']} quotes used, {s['skipped']} skipped {s['skippedWhy'] or ''}")
    p = s["plain"]
    print(f"plain route (no guide points): {p['correct']}% correct, {p['exact']}% exact; "
          f"{s['plainWrong']} trips where it is wrong")
    print("\ncorrect = the driver's route is within max(50 m, x % of Google's distance) of Google's distance\n")
    head = f"{'version':8} {'correct':>8} {'exact':>6} {'fixes':>6} {'broke':>5} {'approved':>8} {'off p50':>7} {'off p90':>7} {'pts':>4} {'ms p50':>6} {'ms p90':>6} {'>8KB':>5} {'max KB':>6}"
    print(head)
    for v, b in s["versions"].items():
        f = lambda x, suf="": "-" if x is None else f"{x}{suf}"
        print(f"{v:8} {f(b['correct'], '%'):>8} {f(b['exact'], '%'):>6} {f(b['fixedOfWrong'], '%'):>6} {b['broke']:>5} "
              f"{f(b['guided'], '%'):>7} {f(b['offMedian']):>7} {f(b['offP90']):>7} {f(b['guidesMedian']):>4} "
              f"{f(b['msMedian']):>6} {f(b['msP90']):>6} {f(b['over8kb'], '%'):>5} {b['maxUrlKb']:>6}")
    print("\nfixes = of the trips where the plain route is wrong, % this version gets right; "
          "broke = trips the plain route had right but this version got wrong")
    for v, b in s["versions"].items():
        print(f"  {v}: " + ", ".join(f"{k} {n}" for k, n in sorted(b["reasons"].items(), key=lambda x: -x[1])))


if __name__ == "__main__":
    main()
