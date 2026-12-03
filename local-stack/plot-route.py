#!/usr/bin/env python3
"""Plot a guided navigation route on a map, to see what the backend's guide points do.

Reads a quoted route (the cached search route: a RouteInfo JSON with "points", or a plain list of
{"lat","lon"} points), asks OSRM for the plain route, picks guide points with the same rules as the
backend (Domain/Action/UI/Route.hs, divergenceGuidePoints: only where the quote is over 50 m from the
plain route, one per such stretch), asks OSRM for the route through them, and writes an HTML map:

    orange the quoted Google route, with its own points as dots (drawn on top)
    red    the guide points (numbered)
    blue   the route through them      green  the plain OSRM route
Each line can be switched on and off from the box in the corner.

The legend shows the distances and which route the backend would return (the guided one only when
it is at most max(50 m, 3 % of the quote) longer than the quote).

Usage:
    ./plot-route.py cached-route.json                       # local stack OSRM on :5001
    ./plot-route.py cached-route.json --osrm http://host:port
    ./plot-route.py cached-route.json --origin 12.93,77.62  # driver position (default: route start)

Keep the rules below in step with Route.hs when they change there.
"""
import argparse
import bisect
import json
import math
import re
import subprocess
import sys
from pathlib import Path

DIVERGENCE_METERS = 50
GUIDE_END_MARGIN_METERS = 200
MAX_GUIDE_POINTS = 25
GUIDE_MAX_EXTRA_METERS = 50
GUIDE_MAX_EXTRA_SHARE = 0.03
GUIDE_SNAP_RADIUS_METERS = 30


def meters_between(a, b):
    """Haversine distance, as Kernel.Utils.CalculateDistance.distanceBetweenInMeters."""
    r = 6371000
    dlat, dlon = math.radians(b[0] - a[0]), math.radians(b[1] - a[1])
    h = math.sin(dlat / 2) ** 2 + math.cos(math.radians(a[0])) * math.cos(math.radians(b[0])) * math.sin(dlon / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(h), math.sqrt(1 - h))


def meters_to_line(line, point):
    """Distance from point to the nearest part of line, on a local flat projection."""
    k = 111195
    def local(q):
        return ((q[1] - point[1]) * k * math.cos(math.radians(point[0])), (q[0] - point[0]) * k)
    best = float("inf")
    for a, b in zip(line, line[1:]):
        (ax, ay), (bx, by) = local(a), local(b)
        dx, dy = bx - ax, by - ay
        length_sq = dx * dx + dy * dy
        t = 0 if length_sq <= 0 else max(0, min(1, -(ax * dx + ay * dy) / length_sq))
        best = min(best, math.hypot(ax + t * dx, ay + t * dy))
    return best


def guide_points(route, plain_line):
    """The backend's divergenceGuidePoints: for each run of quoted points over 50 m from the plain
    route (away from both ends), the one furthest from it. Returns (points, quoted length)."""
    along = [0.0]
    for a, b in zip(route, route[1:]):
        along.append(along[-1] + meters_between(a, b))
    total = along[-1]
    if len(route) < 2 or len(plain_line) < 2:
        return [], total
    destination = route[-1]
    runs, current, previous = [], [], None
    for i, (point, metres) in enumerate(zip(route, along)):
        if metres < GUIDE_END_MARGIN_METERS or metres > total - GUIDE_END_MARGIN_METERS:
            continue
        if meters_between(point, destination) < GUIDE_END_MARGIN_METERS:
            continue
        gap = meters_to_line(plain_line, point)
        if gap <= DIVERGENCE_METERS:
            continue
        if previous is not None and i != previous + 1:
            runs.append(current)
            current = []
        current.append((gap, point))
        previous = i
    if current:
        runs.append(current)
    return [max(run)[1] for run in runs][:MAX_GUIDE_POINTS], total


def decode_polyline6(text):
    coords, index, lat, lon = [], 0, 0, 0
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
        coords.append((lat / 1e6, lon / 1e6))
    return coords


def osrm_route(base, origin, guides, destination):
    """OSRM route from origin through the guide points to destination, as the backend asks for it."""
    stops = [origin] + guides + [destination]
    coords = ";".join(f"{lon},{lat}" for lat, lon in stops)
    query = "overview=full&geometries=polyline6&continue_straight=true"
    if guides:
        query += f"&waypoints=0;{len(stops) - 1}"
        query += "&radiuses=" + ";".join(["unlimited"] + [str(GUIDE_SNAP_RADIUS_METERS)] * len(guides) + ["unlimited"])
    url = f"{base.rstrip('/')}/route/v1/driving/{coords}?{query}"
    out = subprocess.run(["curl", "-s", "--max-time", "20", url], capture_output=True, text=True)
    try:
        body = json.loads(out.stdout)
    except json.JSONDecodeError:
        sys.exit(f"OSRM did not answer at {base}: {out.stdout[:200] or out.stderr[:200]}")
    if body.get("code") != "Ok":
        return None, f"{body.get('code')}: {body.get('message', '')}"
    route = body["routes"][0]
    return {"distance": route["distance"], "line": decode_polyline6(route["geometry"])}, None


def read_route(path):
    data = json.loads(Path(path).read_text())
    if isinstance(data, str):
        data = json.loads(data)
    points = data.get("points") if isinstance(data, dict) else data
    if not points:
        sys.exit(f"no points in {path}")
    quoted = data.get("distance") if isinstance(data, dict) else None
    return [(p["lat"], p["lon"]) if isinstance(p, dict) else (p[0], p[1]) for p in points], quoted


def html_page(quoted_line, guides, guided, plain, summary):
    data = json.dumps({"quoted": quoted_line, "guides": guides, "guided": guided and guided["line"], "plain": plain and plain["line"]})
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Guided route check</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<style>
  html, body, #map {{ height: 100%; margin: 0; }}
  .legend {{ background: #fff; padding: 10px 12px; font: 13px/1.5 system-ui, sans-serif; border-radius: 6px;
             box-shadow: 0 1px 4px rgba(0,0,0,.3); max-width: 320px; }}
  .legend i {{ display: inline-block; width: 18px; height: 4px; margin-right: 6px; vertical-align: middle; }}
  .pick {{ font-weight: 600; margin-top: 6px; }}
  .num {{ background: #d62728; color: #fff; border-radius: 50%; width: 18px; height: 18px; font: 11px/18px system-ui;
          text-align: center; border: 1px solid #fff; }}
</style></head>
<body><div id="map"></div>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
const d = {data};
const map = L.map('map');
L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{{z}}/{{y}}/{{x}}', {{maxZoom: 19, attribution: 'Tiles © Esri'}}).addTo(map);
const layers = {{}};
if (d.plain) layers['Plain OSRM (green)'] = L.polyline(d.plain, {{color: '#2ca02c', weight: 8, opacity: .7}}).addTo(map);
if (d.guided) layers['Guided (blue)'] = L.polyline(d.guided, {{color: '#1f5fd6', weight: 4, opacity: .95, dashArray: '8 6'}}).addTo(map);
const quoted = L.polyline(d.quoted, {{color: '#ff7f0e', weight: 3, opacity: 1}});
const quotedPoints = L.layerGroup(d.quoted.map((p, i) => L.circleMarker(p, {{radius: 3, color: '#ff7f0e', fillColor: '#fff', fillOpacity: 1, weight: 2}}).bindTooltip('Google point ' + i)));
layers['Google quoted route (orange)'] = quoted.addTo(map);
layers['Google route points'] = quotedPoints.addTo(map);
layers['Guide points (red)'] = L.layerGroup(d.guides.map((p, i) => L.marker(p, {{icon: L.divIcon({{className: '', html: '<div class="num">' + (i + 1) + '</div>', iconSize: [18, 18]}})}}))).addTo(map);
L.control.layers(null, layers, {{collapsed: false, position: 'bottomleft'}}).addTo(map);
L.circleMarker(d.quoted[0], {{radius: 7, color: '#000', fillColor: '#fff', fillOpacity: 1}}).bindTooltip('start').addTo(map);
L.circleMarker(d.quoted[d.quoted.length - 1], {{radius: 7, color: '#000', fillColor: '#000', fillOpacity: 1}}).bindTooltip('destination').addTo(map);
map.fitBounds(quoted.getBounds(), {{padding: [30, 30]}});
const legend = L.control({{position: 'topright'}});
legend.onAdd = () => {{ const div = L.DomUtil.create('div', 'legend'); div.innerHTML = {json.dumps(summary)}; return div; }};
legend.addTo(map);
</script></body></html>"""


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("route", help="quoted route JSON (cached RouteInfo, or a list of points)")
    parser.add_argument("--osrm", default="http://localhost:5001", help="OSRM base URL (default: local stack)")
    parser.add_argument("--origin", help="driver position lat,lon (default: start of the quoted route)")
    parser.add_argument("--out", help="HTML file to write (default: next to the route file)")
    args = parser.parse_args()

    route, quoted_distance = read_route(args.route)
    origin = tuple(map(float, args.origin.split(","))) if args.origin else route[0]
    destination = route[-1]

    plain, plain_error = osrm_route(args.osrm, origin, [], destination)
    if plain is None:
        sys.exit(f"plain route failed: {plain_error}")
    guides, total = guide_points(route, plain["line"])
    guided, guided_error = osrm_route(args.osrm, origin, guides, destination) if guides else (None, "none needed")
    quote = quoted_distance or total

    rows = [
        f"<b>Quoted route</b> {total:,.0f} m" + (f" (Google: {quoted_distance:,} m)" if quoted_distance else ""),
        f"<b>Guide points</b> {len(guides)} (where the quote is over {DIVERGENCE_METERS} m from plain)",
        f"<i style='background:#1f5fd6'></i>Guided: " + (f"{guided['distance']:,.0f} m" if guided else guided_error),
        f"<i style='background:#2ca02c'></i>Plain: {plain['distance']:,.0f} m",
        f"<i style='background:#ff7f0e'></i>Google quoted route ({len(route)} points)",
    ]
    if guided:
        extra = guided["distance"] - quote
        allowed = max(GUIDE_MAX_EXTRA_METERS, GUIDE_MAX_EXTRA_SHARE * quote)
        returns_plain = extra > allowed
        rows.append(f"Guided vs quote: {extra:+,.0f} m (allowed +{allowed:,.0f} m)")
        rows.append(f"<div class='pick'>Backend returns: {'PLAIN (guided too long)' if returns_plain else 'GUIDED'}</div>")
    elif not guides:
        rows.append("<div class='pick'>Backend returns: PLAIN (already follows the quote)</div>")
    else:
        rows.append("<div class='pick'>Backend returns: PLAIN (OSRM refused the guide points)</div>")
    summary = "<br>".join(rows)

    out = Path(args.out) if args.out else Path(args.route).with_suffix(".map.html")
    out.write_text(html_page(route, guides, guided, plain, summary))
    print(re.sub(r"<[^>]+>", "", summary.replace("<br>", "\n").replace("<div class='pick'>", "\n")))
    print(f"\nmap: {out}")
    subprocess.run(["open", str(out)])


if __name__ == "__main__":
    main()
