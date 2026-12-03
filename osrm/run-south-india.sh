#!/usr/bin/env bash
# Serves the south India OSRM built by ./build-south-india.sh on port 5002 (the local NY stack's own OSRM is on 5001).
# --max-matching-size 1000: the default 100 is too small for the long /match traces the prototype sends.
HERE=$(cd "$(dirname "$0")" && pwd)
DATA=${OSRM_DATA:-$HERE/data}
ROUTED=${OSRM_BIN:+$OSRM_BIN/bin/osrm-routed}
ROUTED=${ROUTED:-$(command -v osrm-routed || echo /nix/store/fpqab2gn7wcf00qbv2kbx0blqsqflmyv-osrm-backend-5.27.1/bin/osrm-routed)}
cd "$DATA" || exit 1
exec "$ROUTED" --algorithm mld --port "${PORT:-5002}" --max-matching-size 1000 south-india.osrm
