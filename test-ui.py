#!/usr/bin/env python3
"""Local test page for the navigation drop route: run guide-point versions side by side on one quote.

    ./test-ui.py            then open http://localhost:8765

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

import match_guided as proto

HERE = Path(__file__).resolve().parent
PORT = 8765
OSRM = "http://localhost:5002"
DRIVER_API = "http://localhost:8016/ui"
NEWMAN = shutil.which("newman") or "/nix/store/i2j8kprj4lda9ga6bqxyy3xgfyxk8y6f-newman-6.2.2/bin/newman"
PSQL = "/nix/store/41q49skpd13xz917lymq2fnb4mdsympi-postgresql-14.24/bin/psql"
REDIS = "/nix/store/9hj5ginc9j8zs2cqkgr8bxxlg4rbmvb4-redis-7.2.3/bin/redis-cli"
LOCAL = HERE / "local"                       # gitignored: tokens, logs, cached quotes
COLLECTION = HERE / "local-stack" / "ride-in-progress.collection.json"
ENV_FILE = LOCAL / "local.env.json"          # copy of local-stack/local.env.example.json
LAST_RIDE = LOCAL / "test-ui.last-ride.json"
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
                                   spacing=spacing, max_match=max_match)
    return out


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/", "/index.html"):
            self.send_error(404)
            return
        body = (HERE / "test-ui.html").read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/run":
            self.send_error(404)
            return
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        try:
            result = {"ok": True, **run(req)}
        except Exception as e:  # shown on the page
            result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        body = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print("  " + fmt % args)


if __name__ == "__main__":
    print(f"Navigation route versions page: http://localhost:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
