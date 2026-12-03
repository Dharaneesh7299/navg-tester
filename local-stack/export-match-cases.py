#!/usr/bin/env python3
"""Turns the Google routes cached by ./test-trips.sh -f ../examples/match-trips.txt into /match test cases.

For each trip in match-trips.txt whose Google quote was saved (trip-<name>.json), writes:
  match-cases.md    one section per case: why it is hard, Google's points, and ready /match commands
  match-cases.json  the same data for scripts

Two /match commands per case:
  raw     Google's own points, as cached (sparse: one point per bend, long gaps on straight roads)
  filled  points added along Google's line so that no two are more than ~20 m apart (the road between two
          Google points is straight, so the added points lie on it). Capped at 100 points, OSRM's default
          --max-matching-size: on a long route the spacing grows instead.

    ./export-match-cases.py                 # commands use $OSRM, default http://localhost:5001
"""
import json
import math
from pathlib import Path

HERE = Path(__file__).resolve().parent
TRIPS_FILE = HERE.parent / "examples" / "match-trips.txt"
OUT = HERE.parent / "local" / "trips"         # test-trips.sh saves the quotes here (gitignored)
FILL_SPACING_METERS = 20
MAX_MATCH_POINTS = 100
RADIUS_METERS = 20


def meters_between(a, b):
    r = 6371000
    dlat, dlon = math.radians(b[0] - a[0]), math.radians(b[1] - a[1])
    h = math.sin(dlat / 2) ** 2 + math.cos(math.radians(a[0])) * math.cos(math.radians(b[0])) * math.sin(dlon / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(h), math.sqrt(1 - h))


def filled(points):
    """Points along the line every `spacing` metres (Google's own points kept), at most MAX_MATCH_POINTS."""
    total = sum(meters_between(a, b) for a, b in zip(points, points[1:]))
    spacing = max(FILL_SPACING_METERS, total / (MAX_MATCH_POINTS - 1))
    out = [points[0]]
    for a, b in zip(points, points[1:]):
        steps = max(1, math.ceil(meters_between(a, b) / spacing))
        for k in range(1, steps + 1):
            t = k / steps
            out.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
    if len(out) > MAX_MATCH_POINTS:  # many short Google segments: keep an even subset, ends included
        keep = [round(i * (len(out) - 1) / (MAX_MATCH_POINTS - 1)) for i in range(MAX_MATCH_POINTS)]
        out = [out[i] for i in keep]
    return out, spacing


def match_command(points):
    coords = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in points)
    radiuses = ";".join([str(RADIUS_METERS)] * len(points))
    query = f"steps=true&overview=full&geometries=polyline6&gaps=ignore&tidy=true&radiuses={radiuses}"
    return (f'curl -s "${{OSRM:-http://localhost:5001}}/match/v1/driving/{coords}?{query}" \\\n'
            f"  | jq '{{code, matchings: [.matchings[]? | {{confidence, distance}}], unmatched: [.tracepoints[]? | select(. == null)] | length}}'")


def read_quote(path):
    data = json.loads(path.read_text())
    if isinstance(data, str):
        data = json.loads(data)
    return [(p["lat"], p["lon"]) for p in data["points"]], data.get("distance")


def main():
    cases, missing = [], []
    for line in TRIPS_FILE.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        name, pickup, drop, why = (line.split("|") + [""])[:4]
        quote = OUT / f"trip-{name}.json"
        if not quote.exists():
            missing.append(name)
            continue
        points, google_meters = read_quote(quote)
        fill, spacing = filled(points)
        cases.append({"name": name, "why": why, "pickup": pickup, "drop": drop, "googleMeters": google_meters,
                      "googlePoints": points, "filledPoints": fill, "filledSpacingMeters": round(spacing)})

    md = ["# OSRM /match test cases from real Google routes", "",
          "Each case is a Google route quoted at search (Bengaluru, cached by the backend). The question for each:",
          "does `/match` return **one** route (`matchings` has 1 entry) that follows Google's line, with a distance",
          "close to Google's?", "",
          f"- `raw`: Google's points as cached. `filled`: points added along Google's line every ~{FILL_SPACING_METERS} m",
          f"  (at most {MAX_MATCH_POINTS} points, OSRM's default `--max-matching-size`).",
          f"- Every point gets a {RADIUS_METERS} m search radius; `gaps=ignore` stops OSRM splitting the trace on",
          "  time gaps (there are no timestamps), `tidy=true` drops points that are too close together.",
          "- Set `OSRM` to the server to test against (default: the local stack, `http://localhost:5001`).",
          "- Good: `code: Ok`, one matching, confidence near 1, distance within a few % of Google's.",
          "  Bad: several matchings (the route split), `NoMatch`, low confidence, or a distance far from Google's.", ""]
    for i, c in enumerate(cases, 1):
        md += [f"## {i}. {c['name']}", "",
               f"**Why it is hard:** {c['why']}", "",
               f"Pickup `{c['pickup']}` → drop `{c['drop']}` · Google: **{c['googleMeters']} m**, "
               f"{len(c['googlePoints'])} points · filled: {len(c['filledPoints'])} points, ~{c['filledSpacingMeters']} m apart", "",
               "<details><summary>Google's points (lat, lon)</summary>", "", "```",
               *[f"{lat:.6f},{lon:.6f}" for lat, lon in c["googlePoints"]], "```", "</details>", "",
               "raw:", "```bash", match_command(c["googlePoints"]), "```", "",
               "filled:", "```bash", match_command(c["filledPoints"]), "```", ""]
    if missing:
        md += ["## Not included", "", "No saved Google quote (the trip failed or found no cached route): "
               + ", ".join(missing), ""]
    (OUT / "match-cases.md").write_text("\n".join(md))
    (OUT / "match-cases.json").write_text(json.dumps(cases, indent=1))
    print(f"{len(cases)} case(s) written to local/trips/match-cases.md and match-cases.json"
          + (f"; missing: {', '.join(missing)}" if missing else ""))


if __name__ == "__main__":
    main()
