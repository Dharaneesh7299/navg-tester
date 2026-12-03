#!/usr/bin/env bash
# Builds a local OSRM for all of south India (Geofabrik's southern-zone extract: KA, TN, KL, AP, TS, PY) from
# current OSM data, for testing guide points on any south Indian quote.
#   ./build-south-india.sh       download (if missing) and build into $OSRM_DATA (default: osrm/data, gitignored)
#   ./run-south-india.sh         then serve it on port 5002
# Needs osmium and osrm-backend 5.27 (osrm-extract/-partition/-customize) on PATH, or OSMIUM / OSRM_BIN set.
# Takes ~15-25 min and ~6 GB of disk; peak RAM ~6 GB.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
DATA=${OSRM_DATA:-$HERE/data}
mkdir -p "$DATA" && cd "$DATA" || exit 1
O=${OSMIUM:-$(command -v osmium || echo /nix/store/rgm2sb5pgh6s5g1wdlrn8ax8nqg17y9z-osmium-tool-1.19.1/bin/osmium)}
B=${OSRM_BIN:-$(dirname "$(dirname "$(command -v osrm-extract || echo /nix/store/fpqab2gn7wcf00qbv2kbx0blqsqflmyv-osrm-backend-5.27.1/bin/osrm-extract)")")}
date
if [ ! -s southern-zone-latest.osm.pbf ]; then
  curl -fL --retry 3 -o southern-zone-latest.osm.pbf.part https://download.geofabrik.de/asia/india/southern-zone-latest.osm.pbf || exit 1
  mv southern-zone-latest.osm.pbf.part southern-zone-latest.osm.pbf
fi
"$O" fileinfo southern-zone-latest.osm.pbf | grep -i timestamp
"$O" tags-filter --overwrite southern-zone-latest.osm.pbf w/highway -o south-india.osm.pbf || exit 1
# osrm-extract on macOS can crash while shutting down AFTER writing everything; check its files, not its exit code
"$B/bin/osrm-extract" --threads 4 -p "$B/share/osrm/profiles/car.lua" south-india.osm.pbf
[ -s south-india.osrm.ebg ] || { echo "extract wrote nothing"; exit 1; }
"$B/bin/osrm-partition" south-india.osrm || exit 1
"$B/bin/osrm-customize" south-india.osrm || exit 1
date
echo BUILD_DONE
