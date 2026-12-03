#!/usr/bin/env python3
"""Prototype: guide-point versions for the navigation drop route, run side by side on the same quote.

Versions
  v1        The backend today (Route.hs + the kernel), step for step:
              plain /route (driver heading +-45 at the origin) -> quote points matched to it IN ORDER
              (pointer + trackAheadMeters) -> stretches of quote points > 50 m off, not within 200 m of either
              end (measured along the quote) -> one point per stretch, the furthest (max 25) -> /match on a
              +-200 m window round each point, a point every 20 m, batches of <= 99 -> /route through them with
              their hints (pass-through, radius 30, continue_straight) -> PLAIN if refused or longer than the
              quote by more than max(50 m, 3 %).
  v2-<N>    /match per stretch:
              same plain route and stretches as v1 -> each stretch's exact start and end found on the quote
              (where it goes past 50 m) -> ONE /match for the whole stretch plus 200 m before and after: every
              quote point there plus filled points so no gap exceeds --spacing (default 20 m); split into calls
              of --max-match points with a 10-point overlap only when longer -> a stretch /match split into
              pieces is dropped (OSM disagrees with the quote there) -> eligible points: GOOGLE'S OWN POINTS only
              (filled points are context for /match, never picked), matched, moved <= 15 m,
              alternatives_count 0, >= 50 m inside the stretch -> stretch cut into ceil(length / N) equal parts,
              in each part the eligible point furthest from the plain route, >= min(200, N/2) m from the last
              pick -> /route through all picks with their hints -> same length check.
            v2-1000 is "1 point per km" (0-1 km: 1, 1-2 km: 2, ...); v2-500 and v2-250 are denser;
            v2-all sends every eligible matched point.

Measures for every version (so they can be compared):
  remaining   stretches where the final route is still > 50 m off the quote (as the backend's
              remainingDivergences: quote points matched in order)
  quoteOff    metres of the quote (sampled every 20 m, ends excluded) more than 50 m from the final route
  routeOff    metres of the final route more than 50 m from the quote (detours, out-and-backs)

    ./match_guided.py QUOTE [--versions v1,v2-1000,v2-500] [--bearing 45] [--osrm http://localhost:5002]
                            [--spacing 20] [--max-match 99] [--distance METRES] [--json out.json]
QUOTE: cached-route.json (the backend's cache), a JSON list of [lat, lon], lines of "lat,lon", or an encoded
Google polyline (precision 5 or 6).
"""
import argparse
import json
import math
import re
import subprocess
import sys
import time
from pathlib import Path

# The backend's values (Route.hs and the kernel's RoadsClient.hs)
DIVERGENCE_METERS = 50        # divergenceMeters
END_MARGIN_METERS = 200       # guideEndMarginMeters (along the quote)
MAX_GUIDE_POINTS = 25         # maxGuidePoints (v1)
EXTRA_METERS, EXTRA_SHARE = 50, 0.03  # addsDetour
GUIDE_RADIUS_METERS = 30      # guidePointSnapRadiusMeters
BEARING_TOLERANCE = 45        # bearingToleranceDegrees
WINDOW_METERS = 200           # matchWindowMeters (v1)
WINDOW_SPACING_METERS = 20    # matchSpacingMeters (v1)
MATCH_RADIUS_METERS = 20      # matchRadiusMeters
MAX_MATCH_POINTS = 99         # maxMatchPoints, the OSRM servers' --max-matching-size

# v2 only
LEAD_METERS = 200             # /match context before and after a stretch
INSIDE_METERS = 50            # guide points at least this far inside a stretch
MAX_SNAP_METERS = 15          # a matched point moved further than this is not used
OVERLAP_POINTS = 10           # overlap between /match calls when a stretch needs more than one
VIA_CAP = 450                 # OSRM's default --max-viaroute-size is 500 coordinates

K = 111195                    # metres per degree of latitude

VERSIONS = {
    "v1": "Backend today: furthest point per stretch, /match window round it",
    "v2-1000": "Stretch /match, 1 point per km part",
    "v2-500": "Stretch /match, 1 point per 500 m part",
    "v2-250": "Stretch /match, 1 point per 250 m part",
    "v2-all": "Stretch /match, every eligible matched point",
}


# ---------- geometry ----------

def meters_between(a, b):
    r = 6371000
    dlat, dlon = math.radians(b[0] - a[0]), math.radians(b[1] - a[1])
    h = math.sin(dlat / 2) ** 2 + math.cos(math.radians(a[0])) * math.cos(math.radians(b[0])) * math.sin(dlon / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(h), math.sqrt(1 - h))


def cumulative(line):
    out = [0.0]
    for a, b in zip(line, line[1:]):
        out.append(out[-1] + meters_between(a, b))
    return out


def segment_meters(p, a, b):
    """Distance from p to the piece a-b on a local flat projection (as Route.hs segmentMeters)."""
    cos = math.cos(math.radians(p[0]))
    ax, ay = (a[1] - p[1]) * K * cos, (a[0] - p[0]) * K
    bx, by = (b[1] - p[1]) * K * cos, (b[0] - p[0]) * K
    dx, dy = bx - ax, by - ay
    ll = dx * dx + dy * dy
    t = 0 if ll <= 0 else max(0, min(1, -(ax * dx + ay * dy) / ll))
    return math.hypot(ax + t * dx, ay + t * dy)


def meters_to_line(line, p):
    if len(line) < 2:
        return meters_between(line[0], p) if line else float("inf")
    return min(segment_meters(p, a, b) for a, b in zip(line, line[1:]))


def point_at(line, along, m):
    m = max(0.0, min(along[-1], m))
    for i in range(len(line) - 1):
        if along[i + 1] >= m:
            seg = along[i + 1] - along[i]
            t = 0 if seg <= 0 else (m - along[i]) / seg
            a, b = line[i], line[i + 1]
            return (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
    return line[-1]


def samples(line, step=20.0, skip_ends=0.0):
    along = cumulative(line)
    total = along[-1]
    out, m = [], skip_ends
    while m <= total - skip_ends:
        out.append((point_at(line, along, m), m))
        m += step
    return out


def decode_polyline(text, precision):
    coords, index, lat, lon = [], 0, 0, 0
    factor = 10 ** precision
    while index < len(text):
        for is_lon in (False, True):
            shift = result = 0
            while True:
                b = ord(text[index]) - 63
                index += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else result >> 1
            if is_lon:
                lon += delta
            else:
                lat += delta
        coords.append((lat / factor, lon / factor))
    return coords


def decode_polyline6(text):
    return decode_polyline(text, 6)


def fmt(p):
    """A coordinate exactly as sent to OSRM (6 decimals): a hint is valid only for the same input coordinate."""
    return f"{p[1]:.6f},{p[0]:.6f}"


def rounded(p):
    return (round(p[0], 6), round(p[1], 6))


# ---------- reading a quote ----------

def parse_quote(text):
    """(points, distance or None) from cached-route.json, JSON lists, "lat,lon" lines or an encoded polyline."""
    text = text.strip()
    if not text:
        raise ValueError("empty quote")
    if text[0] in "{[\"":
        data = json.loads(text)
        if isinstance(data, str):
            data = json.loads(data)
        distance = None
        if isinstance(data, dict):
            distance = data.get("distance")
            data = data.get("points") or data.get("coordinates") or []
        pts = []
        for p in data:
            if isinstance(p, dict):
                pts.append((float(p["lat"]), float(p.get("lon", p.get("lng")))))
            else:
                pts.append((float(p[0]), float(p[1])))
        return fix_order(pts), distance
    numbers = re.findall(r"-?\d+\.\d+", text)
    if len(numbers) >= 4 and len(numbers) % 2 == 0 and re.fullmatch(r"[\d\s.,;\-\[\]()]+", text):
        pts = [(float(numbers[i]), float(numbers[i + 1])) for i in range(0, len(numbers), 2)]
        return fix_order(pts), None
    for precision in (5, 6):
        try:
            pts = decode_polyline(text.replace("\\\\", "\\"), precision)
        except (IndexError, ValueError):
            continue
        if len(pts) >= 2 and all(abs(a) <= 90 and abs(b) <= 180 for a, b in pts) \
                and max(meters_between(pts[0], p) for p in pts) < 300000:
            return pts, None
    raise ValueError("quote not understood (it starts with: " + repr(text[:60]) + "): give cached-route.json, "
                     "[[lat, lon], ...], 'lat,lon' lines or a polyline")


def fix_order(pts):
    """Bangalore-style data: lat < lon. Swap when every pair looks like lon,lat."""
    if pts and all(abs(a) > abs(b) for a, b in pts) and all(abs(a) > 50 for a, _ in pts):
        return [(b, a) for a, b in pts]
    return pts


# ---------- OSRM ----------

class Osrm:
    def __init__(self, base):
        self.base, self.calls = base.rstrip("/"), []

    def get(self, kind, url, points):
        started = time.time()
        out = subprocess.run(["curl", "-s", "--max-time", "30", url], capture_output=True, text=True).stdout
        self.calls.append({"kind": kind, "ms": round((time.time() - started) * 1000), "points": points, "urlChars": len(url)})
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return {"code": "NoResponse", "message": out[:200] or "no answer (URL too long or OSRM down?)"}

    def route(self, origin, guides, destination, bearing=None):
        """The kernel's navigation route: origin (heading +-45), guide points (pass-through, radius 30, hints), destination."""
        stops = [origin] + [g["point"] for g in guides] + [destination]
        q = "overview=full&geometries=polyline6&continue_straight=true&steps=false"
        if bearing is not None:
            q += "&bearings=" + ";".join([f"{round(bearing) % 360},{BEARING_TOLERANCE}"] + [""] * (len(stops) - 1))
        if guides:
            q += f"&waypoints=0;{len(stops) - 1}"
            q += "&radiuses=" + ";".join(["unlimited"] + [str(GUIDE_RADIUS_METERS)] * len(guides) + ["unlimited"])
            if any(g.get("hint") for g in guides):
                q += "&hints=" + ";".join([""] + [g.get("hint") or "" for g in guides] + [""])
        body = self.get("route", f"{self.base}/route/v1/driving/{';'.join(fmt(p) for p in stops)}?{q}", len(stops))
        if body.get("code") != "Ok":
            return {"error": f"{body.get('code')}: {body.get('message', '')}"}
        r = body["routes"][0]
        return {"distance": r["distance"], "duration": r["duration"], "line": decode_polyline6(r["geometry"])}

    def match(self, points):
        coords = ";".join(fmt(p) for p in points)
        q = "overview=false&gaps=ignore&radiuses=" + ";".join([str(MATCH_RADIUS_METERS)] * len(points))
        return self.get("match", f"{self.base}/match/v1/driving/{coords}?{q}", len(points))


# ---------- the backend's stretch search (Route.hs divergenceGuidePositions) ----------

def track_ahead(quoted_meters):
    return 2 * quoted_meters + 200


def divergent_points(quoted, plain_line):
    """Quote points more than 50 m from the plain route, matched IN ORDER as the backend does:
    [(index, point, metres along the quote, gap)]. None within 200 m of either end (along the quote)."""
    if len(quoted) < 2 or len(plain_line) < 2:
        return []
    along = cumulative(quoted)
    total = along[-1]
    plain_along = cumulative(plain_line)
    pieces = [(plain_along[i], plain_line[i], plain_line[i + 1]) for i in range(len(plain_line) - 1)]
    pointer, matched_m, out = 0, 0.0, []
    for index, (point, metres) in enumerate(zip(quoted, along)):
        pointer_m = pieces[pointer][0] if pointer < len(pieces) else 0
        reachable = []
        for k in range(pointer, len(pieces)):
            if pieces[k][0] - pointer_m <= track_ahead(metres - matched_m):
                reachable.append(k)
            else:
                break
        hit = next((k for k in reachable if segment_meters(point, pieces[k][1], pieces[k][2]) <= DIVERGENCE_METERS), None)
        if hit is not None:
            pointer, matched_m = hit, metres
            continue
        gap = min((segment_meters(point, pieces[k][1], pieces[k][2]) for k in reachable), default=meters_to_line(plain_line, point))
        if END_MARGIN_METERS <= metres <= total - END_MARGIN_METERS:
            out.append((index, point, metres, gap))
    return out


def runs_of(divergent):
    runs = []
    for item in divergent:
        if runs and item[0] == runs[-1][-1][0] + 1:
            runs[-1].append(item)
        else:
            runs.append([item])
    return runs


# ---------- v1: the backend today ----------

def v1_guides(osrm, quoted, along, plain_line, log):
    runs = runs_of(divergent_points(quoted, plain_line))
    picks = [max(run, key=lambda it: it[3]) for run in runs][:MAX_GUIDE_POINTS]
    log["stretches"] = [{"start": round(r[0][2]), "end": round(r[-1][2]), "length": round(r[-1][2] - r[0][2]),
                         "picked": 1 if i < MAX_GUIDE_POINTS else 0} for i, r in enumerate(runs)]
    if not picks:
        return []
    total = along[-1]
    windows = []
    for _, point, m, _ in picks:
        steps = range(1, int(WINDOW_METERS // WINDOW_SPACING_METERS) + 1)
        before = [m - s * WINDOW_SPACING_METERS for s in reversed(steps) if m - s * WINDOW_SPACING_METERS >= 0]
        after = [m + s * WINDOW_SPACING_METERS for s in steps if m + s * WINDOW_SPACING_METERS <= total]
        windows.append([(point_at(quoted, along, x), False) for x in before] + [(point, True)] +
                       [(point_at(quoted, along, x), False) for x in after])
    batches, current, size = [], [], 0
    for i, w in enumerate(windows):
        if current and size + len(w) > MAX_MATCH_POINTS:
            batches.append(current)
            current, size = [], 0
        current.append(i)
        size += len(w)
    if current:
        batches.append(current)
    guides = [None] * len(picks)
    for batch in batches:
        flat = [(i, p, is_guide) for i in batch for p, is_guide in windows[i]]
        body = osrm.match([p for _, p, _ in flat])
        tps = body.get("tracepoints") or [None] * len(flat)
        if body.get("code") not in ("Ok",) and body.get("code") not in ("NoMatch", "TooBig"):
            log["problems"].append(f"/match failed: {body.get('code')} {body.get('message', '')}")
        for (i, p, is_guide), tp in zip(flat, tps):
            log["matchSent"].append(p)
            if tp:
                log["matched"].append((tp["location"][1], tp["location"][0]))
            if is_guide:
                guides[i] = {"point": p, "hint": tp["hint"] if tp else None, "road": tp["name"] if tp else None,
                             "along": round(picks[i][2]), "snap": round(tp["distance"], 1) if tp else None,
                             "doubt": tp.get("alternatives_count") if tp else None}
    return guides


# ---------- v2: /match per stretch ----------

def stretch_extent(run, quoted, along, plain_line, step=10.0):
    """Where the quote actually goes past 50 m off the plain route, between the run's first and last points and
    their neighbours (the run's points are the quote's own, sparse ones)."""
    total = along[-1]
    first, last = run[0][0], run[-1][0]
    start, end = along[first], along[last]
    if first > 0:
        m = along[first - 1]
        while m < along[first]:
            if meters_to_line(plain_line, point_at(quoted, along, m)) > DIVERGENCE_METERS:
                start = m
                break
            m += step
    if last + 1 < len(quoted):
        m = along[last + 1]
        while m > along[last]:
            if meters_to_line(plain_line, point_at(quoted, along, m)) > DIVERGENCE_METERS:
                end = m
                break
            m -= step
    return max(END_MARGIN_METERS, start), min(total - END_MARGIN_METERS, end)


def fill_positions(along, lo, hi, spacing):
    """Positions along the quote from lo to hi: every quote point there, plus filled ones so no gap > spacing."""
    marks = sorted({lo, hi, *[m for m in along if lo < m < hi]})
    out = [marks[0]]
    for a, b in zip(marks, marks[1:]):
        gap = b - a
        n = math.ceil(gap / spacing) if gap > spacing else 1
        out += [a + gap * k / n for k in range(1, n + 1)]
    return out


def match_stretch(osrm, points, max_match, log):
    """/match all points of one stretch; returns per point (tracepoint or None, piece id, confidence)."""
    n = len(points)
    if n <= max_match:
        chunks = [(0, n)]
    else:
        chunks, a = [], 0
        while True:
            b = min(n, a + max_match)
            chunks.append((a, b))
            if b == n:
                break
            a = b - OVERLAP_POINTS
    result = [(None, None, None)] * n
    for c, (a, b) in enumerate(chunks):
        body = osrm.match(points[a:b])
        if body.get("code") != "Ok":
            log["problems"].append(f"/match {body.get('code')}: {body.get('message', '')[:80]}")
        tps = body.get("tracepoints") or [None] * (b - a)
        confs = [mt.get("confidence") for mt in body.get("matchings") or []]
        core_a = a + (OVERLAP_POINTS // 2 if c > 0 else 0)
        core_b = b - (OVERLAP_POINTS - OVERLAP_POINTS // 2) if c < len(chunks) - 1 else b
        for i in range(core_a, core_b):
            tp = tps[i - a]
            mi = tp.get("matchings_index") if tp else None
            result[i] = (tp, (c, mi) if tp else None, confs[mi] if tp and mi is not None and mi < len(confs) else None)
    return result, len(chunks)


def v2_guides(osrm, quoted, along, plain_line, part, spacing, max_match, log):
    runs = runs_of(divergent_points(quoted, plain_line))
    total = along[-1]
    guides = []
    for run in runs:
        s, e = stretch_extent(run, quoted, along, plain_line)
        info = {"start": round(s), "end": round(e), "length": round(e - s), "picked": 0}
        log["stretches"].append(info)
        lo, hi = max(0.0, s - LEAD_METERS), min(total, e + LEAD_METERS)
        # Google's own points are the only ones that can be picked; the filled ones only give /match context
        google_marks = set(along)
        positions, points, is_google, seen = [], [], [], {}
        for m in fill_positions(along, lo, hi, spacing):
            p = rounded(point_at(quoted, along, m))
            if fmt(p) in seen:
                if m in google_marks:
                    is_google[seen[fmt(p)]] = True
                continue
            seen[fmt(p)] = len(points)
            positions.append(m)
            points.append(p)
            is_google.append(m in google_marks)
        matched, calls = match_stretch(osrm, points, max_match, log)
        log["matchSent"] += points
        log["matched"] += [(tp["location"][1], tp["location"][0]) for tp, _, _ in matched if tp]
        core = [i for i, m in enumerate(positions) if s <= m <= e]
        # pieces are counted within each /match call: two calls for one long stretch are not a split
        pieces = {matched[i][1] for i in core if matched[i][1] is not None}
        per_call = {}
        for call, piece in pieces:
            per_call.setdefault(call, set()).add(piece)
        split = max((len(v) for v in per_call.values()), default=0)
        confs = [matched[i][2] for i in core if matched[i][2] is not None]
        info.update(pointsSent=len(points), calls=calls,
                    unmatched=sum(1 for i in core if matched[i][0] is None),
                    doubtful=sum(1 for i in core if matched[i][0] and matched[i][0].get("alternatives_count", 0) > 0),
                    pieces=split, minConfidence=round(min(confs), 3) if confs else None)
        if not pieces:
            info["dropped"] = "nothing matched"
            continue
        if split > 1:
            info["dropped"] = f"/match split it into {split} pieces (OSM disagrees with the quote here)"
            continue
        inside = INSIDE_METERS if e - s > 2 * INSIDE_METERS else 0
        eligible = []
        for i in core:
            tp, _, _ = matched[i]
            m = positions[i]
            if not is_google[i] or tp is None or not (s + inside <= m <= e - inside):
                continue
            if tp["distance"] > MAX_SNAP_METERS or tp.get("alternatives_count", 0) > 0:
                continue
            eligible.append({"point": points[i], "hint": tp["hint"], "road": tp["name"], "along": round(m),
                             "snap": round(tp["distance"], 1), "doubt": tp.get("alternatives_count", 0),
                             "gap": meters_to_line(plain_line, points[i])})
        if not eligible:
            info["dropped"] = "no matched point passed the checks"
            continue
        if part == 0:
            picks = eligible
        else:
            n = max(1, math.ceil((e - s) / part))
            width, min_sep, picks = (e - s) / n, min(200.0, part / 2), []
            for k in range(n):
                a, b = s + k * width, s + (k + 1) * width
                in_part = sorted((g for g in eligible if a <= g["along"] <= b), key=lambda g: -g["gap"])
                pick = next((g for g in in_part if not picks or g["along"] - picks[-1]["along"] >= min_sep), None)
                if pick:
                    picks.append(pick)
        info["picked"] = len(picks)
        guides += picks
    if len(guides) > VIA_CAP:
        log["problems"].append(f"{len(guides)} guide points cut to {VIA_CAP} (OSRM's via limit)")
        step = len(guides) / VIA_CAP
        guides = [guides[int(i * step)] for i in range(VIA_CAP)]
    for g in guides:
        g.pop("gap", None)
    return guides


# ---------- measuring a result against the quote ----------

def measure(quoted, line):
    if not line:
        return {}
    remaining = len(runs_of(divergent_points(quoted, line)))
    quote_off = sum(20 for p, _ in samples(quoted, 20, END_MARGIN_METERS) if meters_to_line(line, p) > DIVERGENCE_METERS)
    route_off = sum(20 for p, _ in samples(line, 20, 0) if meters_to_line(quoted, p) > DIVERGENCE_METERS)
    return {"remaining": remaining, "quoteOff": quote_off, "routeOff": route_off}


# ---------- one version ----------

def run_version(version, base, quoted, origin, destination, quote_meters=None, bearing=None,
                spacing=20.0, max_match=MAX_MATCH_POINTS):
    started = time.time()
    osrm = Osrm(base)
    along = cumulative(quoted)
    quote = quote_meters or along[-1]
    allowed = max(EXTRA_METERS, EXTRA_SHARE * quote)
    log = {"version": version, "label": VERSIONS[version], "quote": quote, "allowedExtra": allowed,
           "stretches": [], "matchSent": [], "matched": [], "problems": [], "guides": []}

    def finish(decision, reason, route, guided=None):
        log.update(decision=decision, reason=reason, distance=route["distance"] if route else None,
                   line=route["line"] if route else [], guidedDistance=guided["distance"] if guided and "distance" in guided else None,
                   guidedLine=guided["line"] if guided and "line" in guided else [],
                   calls=osrm.calls, ms=round((time.time() - started) * 1000),
                   osrmMs=sum(c["ms"] for c in osrm.calls))
        log["measure"] = measure(quoted, log["line"])
        return log

    plain = osrm.route(origin, [], destination, bearing)
    if "error" in plain:
        return finish("ERROR", plain["error"], None)
    log["plainDistance"], log["plainLine"] = plain["distance"], plain["line"]
    if version == "v1":
        guides = [g for g in v1_guides(osrm, quoted, along, plain["line"], log) if g]
    else:
        part = 0 if version == "v2-all" else int(version.split("-")[1])
        guides = v2_guides(osrm, quoted, along, plain["line"], part, spacing, max_match, log)
    log["guides"] = guides
    if not log["stretches"]:
        return finish("PLAIN", "follows_quote", plain)
    if not guides:
        return finish("PLAIN", "no_usable_guide_points", plain)
    guided = osrm.route(origin, guides, destination, bearing)
    if "error" in guided:
        log["problems"].append(f"OSRM refused the guide points: {guided['error']}")
        return finish("PLAIN", "guide_points_refused", plain, guided)
    if guided["distance"] - quote > allowed:
        log["problems"].append(f"{round(guided['distance'] - quote)} m longer than the quote (allowed {round(allowed)})")
        return finish("PLAIN", "guided_too_long", plain, guided)
    return finish("GUIDED", "follows_quote_through_guide_points", guided, guided)


def run_all(versions, base, quoted, origin=None, destination=None, quote_meters=None, bearing=None,
            spacing=20.0, max_match=MAX_MATCH_POINTS):
    origin, destination = origin or quoted[0], destination or quoted[-1]
    return [run_version(v, base, quoted, origin, destination, quote_meters, bearing, spacing, max_match) for v in versions]


# ---------- CLI ----------

def table(results):
    m = lambda v: "-" if v is None else f"{round(v)}"
    rows = [
        ("decision", lambda r: r["decision"]),
        ("reason", lambda r: r["reason"]),
        ("final m", lambda r: m(r.get("distance"))),
        ("guided m (before check)", lambda r: m(r.get("guidedDistance"))),
        ("over quote m", lambda r: m(r["distance"] - r["quote"]) if r.get("distance") else "-"),
        ("stretches", lambda r: str(len(r["stretches"]))),
        ("stretches dropped", lambda r: str(sum(1 for s in r["stretches"] if s.get("dropped")))),
        ("guide points", lambda r: str(len(r["guides"]))),
        ("with hint", lambda r: str(sum(1 for g in r["guides"] if g.get("hint")))),
        ("/match points sent", lambda r: str(len(r["matchSent"]))),
        ("OSRM calls", lambda r: str(len(r["calls"]))),
        ("OSRM ms", lambda r: str(r["osrmMs"])),
        ("remaining stretches", lambda r: str(r["measure"].get("remaining", "-"))),
        ("quote off route m", lambda r: str(r["measure"].get("quoteOff", "-"))),
        ("route off quote m", lambda r: str(r["measure"].get("routeOff", "-"))),
    ]
    width = 26
    out = ["".ljust(width) + "".join(r["version"].ljust(16) for r in results)]
    for name, f in rows:
        out.append(name.ljust(width) + "".join(str(f(r))[:15].ljust(16) for r in results))
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("quote")
    ap.add_argument("--versions", default="v1,v2-1000,v2-500,v2-250")
    ap.add_argument("--osrm", default="http://localhost:5002")
    ap.add_argument("--bearing", type=float)
    ap.add_argument("--spacing", type=float, default=20.0)
    ap.add_argument("--max-match", type=int, default=MAX_MATCH_POINTS)
    ap.add_argument("--distance", type=float, help="the quote's own length in metres (Google's distance)")
    ap.add_argument("--json", help="write the full results here")
    a = ap.parse_args()
    quoted, distance = parse_quote(Path(a.quote).read_text())
    versions = [v.strip() for v in a.versions.split(",") if v.strip()]
    unknown = [v for v in versions if v not in VERSIONS]
    if unknown:
        sys.exit(f"unknown version(s) {unknown}; known: {', '.join(VERSIONS)}")
    results = run_all(versions, a.osrm, quoted, quote_meters=a.distance or distance, bearing=a.bearing,
                      spacing=a.spacing, max_match=a.max_match)
    print(f"quote: {len(quoted)} points, {round(a.distance or distance or cumulative(quoted)[-1])} m; "
          f"plain: {round(results[0].get('plainDistance') or 0)} m; allowed over quote: {round(results[0]['allowedExtra'])} m\n")
    print(table(results))
    for r in results:
        for s in r["stretches"]:
            if s.get("dropped"):
                print(f"  {r['version']}: stretch {s['start']}-{s['end']} m dropped: {s['dropped']}")
        for p in r["problems"]:
            print(f"  {r['version']}: {p}")
    if a.json:
        Path(a.json).write_text(json.dumps(results))


if __name__ == "__main__":
    main()
