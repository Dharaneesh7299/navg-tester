#!/usr/bin/env python3
"""Local test page for the navigation drop route: run guide-point versions side by side on one quote.

    ./test-ui.py            then open http://localhost:8765

Batch page (http://localhost:8765/batch): run the versions over an export of many quotes, saved as jobs in
local/batches, reopened and drawn route by route (batch.py).

Two ways to get the quote (the route the driver should follow):
  Paste / draw   paste Google's route (cached-route.json, [[lat, lon], ...], "lat,lon" lines or an encoded
                 polyline), or click points along it on the map. Needs only OSRM (localhost:5002, south India), no backend.
  Book a ride    books and starts a local ride between pickup and drop with newman and reads its cached quote.
                 NOTE: the local stack makes that quote with OSRM, not Google, so it rarely differs from the
                 plain route. Use it to check that v1 gives exactly what the backend returns (parity).

Every selected version (match_guided.py) runs on the same quote; the page draws each one and a table of the
differences.
"""
import json
import os
import shutil
import subprocess
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import batch
import match_guided as proto

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("PORT", 8765))
OSRM = "http://localhost:5002"
DRIVER_API = "http://localhost:8016/ui"
NEWMAN = shutil.which("newman") or "/nix/store/i2j8kprj4lda9ga6bqxyy3xgfyxk8y6f-newman-6.2.2/bin/newman"
PSQL = "/nix/store/41q49skpd13xz917lymq2fnb4mdsympi-postgresql-14.24/bin/psql"
REDIS = "/nix/store/9hj5ginc9j8zs2cqkgr8bxxlg4rbmvb4-redis-7.2.3/bin/redis-cli"
LOCAL = HERE / "local"                       # gitignored: tokens, logs, cached quotes
COLLECTION = HERE / "local-stack" / "ride-in-progress.collection.json"
ENV_FILE = LOCAL / "local.env.json"          # copy of local-stack/local.env.example.json
LAST_RIDE = LOCAL / "test-ui.last-ride.json"
JOB = {"job": None}                          # the batch run in progress (one at a time)
# the nammayatri backend checkout (its process-compose socket has the driver app's log)
NY_REPO = Path(os.environ.get("NY_REPO", HERE.parent / "nammayatri"))
PROCESS_COMPOSE_SOCKET = NY_REPO / "data" / "process-compose.sock"


def sql(query):
    out = subprocess.run(
        [PSQL, "-h", "localhost", "-p", "5434", "-U", "atlas_superuser", "-d", "atlas_dev", "-At", "-F", "|", "-c", query],
        capture_output=True, text=True, env={**os.environ, "PGPASSWORD": "atlas"},
    )
    return [line.split("|") for line in out.stdout.splitlines() if line]


def post_json(url, body, token):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "token": token})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e:
        return {"error": e.code, "body": e.read().decode()[:300]}


def end_rides_in_progress():
    """Ends the ride this page booked last (a new ride sits only in Redis for a few seconds before the
    drainer copies it to Postgres, so it is ended by its saved id) and every ride Postgres has in progress."""
    ended = []
    if LAST_RIDE.exists():
        last = json.loads(LAST_RIDE.read_text())
        resp = post_json(f"{DRIVER_API}/driver/ride/{last['ride']}/end", {"point": {"lat": last["drop"][0], "lon": last["drop"][1]}}, last["token"])
        ended.append(f"{last['ride']}: {resp.get('result', resp) if isinstance(resp, dict) else resp}")
        LAST_RIDE.unlink()
    rows = sql("""select r.id, t.token, coalesce(tl.lat, fl.lat), coalesce(tl.lon, fl.lon)
                  from atlas_driver_offer_bpp.ride r
                  join atlas_driver_offer_bpp.booking b on b.id = r.booking_id
                  join atlas_driver_offer_bpp.location fl on fl.id = b.from_location_id
                  left join atlas_driver_offer_bpp.location tl on tl.id = b.to_location_id
                  join lateral (select token from atlas_driver_offer_bpp.registration_token
                                where entity_id = r.driver_id order by created_at desc limit 1) t on true
                  where r.status = 'INPROGRESS'""")
    for ride, token, lat, lon in rows:
        resp = post_json(f"{DRIVER_API}/driver/ride/{ride}/end", {"point": {"lat": float(lat), "lon": float(lon)}}, token)
        ended.append(f"{ride}: {resp.get('result', resp) if isinstance(resp, dict) else resp}")
    return ended


def book_ride(pickup, drop):
    """Books and starts a ride with newman; returns the ride's id, its driver's token and the rider's search id
    (the Beckn transaction id, which the quote's cache key is built from)."""
    LOCAL.mkdir(exist_ok=True)
    if not ENV_FILE.exists():
        raise RuntimeError(f"no {ENV_FILE}: copy local-stack/local.env.example.json there first")
    exported = LOCAL / "test-ui.env.out.json"
    exported.unlink(missing_ok=True)
    args = [NEWMAN, "run", str(COLLECTION), "-e", str(ENV_FILE), "--bail",
            "--export-environment", str(exported),
            "--reporters", "cli", "--reporter-cli-no-console",
            "--env-var", f"origin_lat={pickup[0]}", "--env-var", f"origin_lon={pickup[1]}",
            "--env-var", f"dest_lat={drop[0]}", "--env-var", f"dest_lon={drop[1]}"]
    out = subprocess.run(args, cwd=HERE, capture_output=True, text=True)
    (LOCAL / "test-ui.newman.log").write_text(out.stdout + out.stderr)
    if out.returncode != 0:
        failed = [line for line in out.stdout.splitlines() if "✗" in line or "Error" in line][:6]
        raise RuntimeError("newman failed (see local/test-ui.newman.log): " + " | ".join(failed))
    values = {v["key"]: v["value"] for v in json.loads(exported.read_text())["values"]}
    if not all(values.get(k) for k in ("driver_ride_id", "driver_token", "searchId")):
        raise RuntimeError("newman finished but did not record the ride id, driver token or search id (see local/test-ui.newman.log)")
    LAST_RIDE.write_text(json.dumps({"ride": values["driver_ride_id"], "token": values["driver_token"], "drop": list(drop)}))
    return values["driver_ride_id"], values["driver_token"], values["searchId"]


def redis(*args):
    return subprocess.run([REDIS, *args], capture_output=True, text=True).stdout.strip()


def quote_for(txn, wait_seconds=10):
    """The quoted route cached at search under Driver:Search:Request:<txn> (saved to local/cached-route.json).
    Every cluster node is scanned (a scan only sees its own node); retried for a few seconds."""
    nodes = ["6379"] + [line.split()[1].split("@")[0].split(":")[1] for line in redis("-p", "30001", "cluster", "nodes").splitlines() if line]
    deadline = time.time() + wait_seconds
    while True:
        for port in nodes:
            key = next(iter(redis("-p", port, "--scan", "--pattern", f"*Driver:Search:Request:{txn}*").splitlines()), "")
            if key:
                raw = redis("-c", "-p", port, "GET", key)
                (LOCAL / "cached-route.json").write_text(raw if raw.startswith("{") else json.loads(raw))
                return proto.parse_quote(raw)
        if time.time() > deadline:
            raise RuntimeError(f"no cached quoted route for search {txn} on Redis ports {', '.join(nodes)} after {wait_seconds} s")
        time.sleep(1)


def backend_decision():
    if PROCESS_COMPOSE_SOCKET.exists():
        out = subprocess.run(["curl", "-s", "--unix-socket", str(PROCESS_COMPOSE_SOCKET),
                              "http://localhost/process/logs/dynamic-offer-driver-app-exe/0/2000"], capture_output=True, text=True).stdout
    else:
        log = Path("/tmp/dynamic-offer-driver-app.log")
        out = log.read_text(errors="ignore")[-400000:] if log.exists() else ""
    lines = [part.split('"')[0] for part in out.split("NavigationRouteDecision")[1:]]
    return ("NavigationRouteDecision" + lines[-1]) if lines else None


JOBS_DIR = LOCAL / "batches"                 # saved batch jobs: <time>.json (every line) + <time>.meta.json


def batch_start(req):
    """Starts a batch over the uploaded export; it is saved to local/batches/<start time> when done."""
    if JOB["job"] and JOB["job"].state == "running":
        raise RuntimeError("a batch is already running: stop it first")
    quotes, skipped = batch.load(req.get("text") or "")
    if not quotes:
        raise RuntimeError(f"no routes found in the file ({len(skipped)} rows without one)")
    limit = int(req.get("limit") or 0)
    if limit:
        quotes = quotes[:limit]
    versions = [v for v in req.get("versions") or [] if v in proto.VERSIONS]
    if not versions:
        raise RuntimeError("pick at least one version")
    settings = {"spacing": float(req.get("spacing") or 40), "max_match": int(req.get("maxMatch") or proto.MAX_MATCH_POINTS),
                "end_margin": float(req["endMargin"]) if req.get("endMargin") not in (None, "") else proto.DEFAULT_V2_END_MARGIN,
                "extra_share": float(req["extraShare"]) / 100 if req.get("extraShare") not in (None, "") else proto.DEFAULT_EXTRA_SHARE}
    job = batch.Job(quotes, versions, (req.get("osrm") or OSRM).strip(), settings,
                    int(req.get("workers") or 4), None, JOBS_DIR, req.get("name") or "")
    JOB["job"] = job
    return {"id": job.id, "total": len(quotes), "skippedReading": len(skipped)}


def job_running():
    job = JOB["job"]
    return job if job and job.state == "running" else None


def jobs_list(_req=None):
    running = job_running()
    saved = batch.list_jobs(JOBS_DIR)
    if running:
        saved = [running.status()] + [j for j in saved if j["id"] != running.id]
    return {"jobs": saved}


def job_get(req):
    """A job's summary and rows (without the lines): the one running, else a saved one."""
    job = JOB["job"]
    if job and job.id == req.get("id") and (job.state == "running" or not (JOBS_DIR / f"{job.id}.json").exists()):
        return job.status(rows=True)
    full = batch.load_job(JOBS_DIR, req["id"])
    full["rows"] = [{k: v for k, v in r.items() if k != "geo"} for r in full["rows"]]
    return full


def route_get(req):
    """One route of a job, with its lines (Google, plain, every version's output / refused route / guide points)."""
    job = JOB["job"]
    if job and job.id == req.get("job"):
        row, info = job.geo(req["id"]), job.status()
    else:
        info = batch.load_job(JOBS_DIR, req["job"])
        row = next((r for r in info["rows"] if r["id"] == req["id"]), None)
    if not row:
        raise RuntimeError(f"route {req['id']} is not in job {req.get('job')}")
    explain_dropped(row, info)
    # the refused guided route's own numbers: how close it was, and where it leaves Google
    geo = row.get("geo") or {}
    quoted = [tuple(p) for p in geo.get("quoted") or []]
    plain = [tuple(p) for p in geo.get("plain") or []]
    for v, g in (geo.get("versions") or {}).items():
        # the parts of the route the driver would get from this version (refused one if rejected) that leave Google
        shown = [tuple(p) for p in (g.get("refused") or g.get("line") or [])]
        if quoted and len(shown) > 1 and v in row.get("versions", {}):
            row["versions"][v]["awayParts"] = away_parts(shown, quoted)
        line = [tuple(p) for p in g.get("line") or []]
        if plain and len(line) > 1 and v in row.get("versions", {}):
            pts = proto.samples(line, 20, 0)
            row["versions"][v]["samePlain"] = round(100 * sum(1 for p, _ in pts if proto.meters_to_line(plain, p) <= 20) / max(1, len(pts)))
        refused = [tuple(p) for p in g.get("refused") or []]
        if quoted and len(refused) > 1 and v in row.get("versions", {}):
            m = proto.measure(quoted, refused, 0)
            away = [a for p, a in proto.samples(refused, 10, 0) if proto.meters_to_line(quoted, p) > proto.DIVERGENCE_METERS]
            row["versions"][v]["refusedOff"] = {"quoteOff": m["quoteOff"], "routeOff": m["routeOff"],
                                                "from": round(away[0]) if away else None, "to": round(away[-1]) if away else None,
                                                "length": round(proto.cumulative(refused)[-1])}
    return {"route": row}


def away_parts(line, quoted):
    """Pieces of `line` more than 50 m from Google's route: [{line, length, from}] (from = metres along the line)."""
    parts, cur = [], None
    for p, a in proto.samples(line, 10, 0):
        if proto.meters_to_line(quoted, p) > proto.DIVERGENCE_METERS:
            if cur is None:
                cur = {"line": [], "from": round(a)}
            cur["line"].append([round(p[0], 5), round(p[1], 5)])
            cur["to"] = round(a)
        elif cur is not None:
            parts.append(cur); cur = None
    if cur is not None:
        parts.append(cur)
    for c in parts:
        c["length"] = c["to"] - c["from"] + 10
    return [c for c in parts if len(c["line"]) > 1]


def explain_dropped(row, info):
    """Jobs saved before 'droppedWhy' existed only count dropped stretches. Re-run those versions on this one route,
    with the job's settings and OSRM, to say where and why. Marked 'rerun' so the page can say it was recomputed."""
    todo = [v for v, x in row.get("versions", {}).items() if x.get("dropped") and "droppedWhy" not in x and v in proto.VERSIONS]
    quoted = [tuple(p) for p in (row.get("geo") or {}).get("quoted") or []]
    if not todo or len(quoted) < 2:
        return
    settings = {k: v for k, v in (info.get("settings") or {}).items() if k in ("spacing", "max_match", "end_margin", "extra_share")}
    try:
        results = proto.run_all(todo, info.get("osrm") or OSRM, quoted, quote_meters=row["quote"], **settings)
    except Exception as e:
        for v in todo:
            row["versions"][v]["droppedWhy"] = [{"from": None, "to": None, "why": f"could not re-run: {e}"}]
        return
    for res in results:
        x = row["versions"][res["version"]]
        x["droppedWhy"] = [{"from": round(st["start"]), "to": round(st["end"]), "why": st["dropped"]}
                           for st in res["stretches"] if st.get("dropped")]
        x["droppedRerun"] = True
        if len(x["droppedWhy"]) != x["dropped"] or round(res["distance"]) != round(x["distance"]):
            x["droppedWhy"].append({"from": None, "to": None, "why": "re-run differs from the saved result (OSRM or code changed since)"})


def job_delete(req):
    if job_running() and job_running().id == req.get("id"):
        raise RuntimeError("stop the job before deleting it")
    batch.delete_job(JOBS_DIR, req["id"])
    return {}


def run(req):
    versions = [v for v in req.get("versions") or ["v1", "v2-1000"] if v in proto.VERSIONS]
    osrm = (req.get("osrm") or OSRM).strip()
    bearing = req.get("bearing")
    bearing = float(bearing) if bearing not in (None, "") else None
    spacing = float(req.get("spacing") or 20)
    max_match = int(req.get("maxMatch") or proto.MAX_MATCH_POINTS)
    out = {"source": req["source"]}

    if req["source"] == "book":
        pickup, drop = tuple(req["pickup"]), tuple(req["drop"])
        out["ended"] = end_rides_in_progress()
        ride, token, search_id = book_ride(pickup, drop)
        quoted, distance = quote_for(search_id)
        body = {"origin": {"lat": quoted[0][0], "lon": quoted[0][1]}, "waypoints": [{"lat": drop[0], "lon": drop[1]}], "rideId": ride}
        if bearing is not None:
            body["bearing"] = bearing
        resp = post_json(f"{DRIVER_API}/navigation/route", body, token)
        out["ride"] = ride
        out["backend"] = {"error": resp} if not isinstance(resp, dict) or "routes" not in resp else {
            "followsSearchRoute": resp.get("followsSearchRoute"),
            "distance": resp["routes"][0]["distance"] if resp["routes"] else None,
            "line": proto.decode_polyline6(resp["routes"][0]["geometry"]) if resp["routes"] else [],
        }
        out["backendLog"] = backend_decision()
    else:
        quoted, distance = proto.parse_quote(req.get("quoteText") or "")
        if len(quoted) < 2:
            raise RuntimeError("the quote needs at least 2 points")
    if req.get("googleDistance"):
        distance = float(req["googleDistance"])
    out["quoted"] = quoted
    out["quoteDistance"] = distance or proto.cumulative(quoted)[-1]
    out["quoteDistanceGiven"] = bool(distance)
    end_margin = float(req["endMargin"]) if req.get("endMargin") not in (None, "") else proto.DEFAULT_V2_END_MARGIN
    out["results"] = proto.run_all(versions, osrm, quoted, quote_meters=distance, bearing=bearing, end_margin=end_margin,
                                   extra_share=float(req["extraShare"]) / 100 if req.get("extraShare") not in (None, "") else proto.DEFAULT_EXTRA_SHARE,
                                   spacing=spacing, max_match=max_match)
    return out


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        pages = {"/": "test-ui.html", "/index.html": "test-ui.html", "/batch": "batch.html"}
        if path in pages:
            body = (HERE / pages[path]).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/jobs":
            return self.reply({"ok": True, **jobs_list()})
        self.send_error(404)

    def do_POST(self):
        handlers = {"/run": run, "/batch/start": batch_start, "/batch/stop": lambda r: (JOB["job"] and JOB["job"].stop()) or {},
                    "/api/job": job_get, "/api/route": route_get, "/api/job/delete": job_delete}
        if self.path not in handlers:
            self.send_error(404)
            return
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        try:
            result = {"ok": True, **handlers[self.path](req)}
        except Exception as e:  # shown on the page
            result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        self.reply(result)

    def reply(self, result):
        body = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print("  " + fmt % args)


if __name__ == "__main__":
    print(f"Single route: http://localhost:{PORT}    Batch: http://localhost:{PORT}/batch")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
