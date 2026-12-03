#!/usr/bin/env python3
"""For every point of a quote: how far is the nearest road the OSRM server knows?

Guide points need a road within 30 m (/route) and /match within 20 m. A point further than that is either
outside the OSRM server's map data or on a road it doesn't have.

    ./check-quote.py quote.json [--osrm http://localhost:5002]
"""
import argparse
import json
import subprocess
from pathlib import Path

import match_guided as proto


def nearest(base, p):
    out = subprocess.run(["curl", "-s", "--max-time", "10", f"{base}/nearest/v1/driving/{proto.fmt(p)}?number=1"],
                         capture_output=True, text=True).stdout
    try:
        w = json.loads(out)["waypoints"][0]
        return w["distance"], w["name"]
    except (ValueError, KeyError, IndexError):
        return None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("quote")
    ap.add_argument("--osrm", default="http://localhost:5002")
    a = ap.parse_args()
    quoted, distance = proto.parse_quote(Path(a.quote).read_text())
    along = proto.cumulative(quoted)
    print(f"{len(quoted)} points, quote {distance or round(along[-1])} m, OSRM {a.osrm}\n")
    far, first_far = 0, None
    print(f"{'#':>4} {'along m':>8}  {'lat':>10} {'lon':>10}  {'nearest road':>12}  name")
    for i, (p, m) in enumerate(zip(quoted, along)):
        d, name = nearest(a.osrm, p)
        flag = "" if d is not None and d <= 20 else ("  <-- no road within 20 m" if d is not None else "  <-- no answer")
        if flag:
            far += 1
            first_far = first_far if first_far is not None else i
        print(f"{i:>4} {round(m):>8}  {p[0]:>10.5f} {p[1]:>10.5f}  {('-' if d is None else f'{d:.0f} m'):>12}  {name or ''}{flag}")
    print(f"\n{far} of {len(quoted)} points have no road within 20 m"
          + (f" (first: point {first_far}, {round(along[first_far])} m along)" if far else " -> the whole quote is on OSRM's map"))


if __name__ == "__main__":
    main()
