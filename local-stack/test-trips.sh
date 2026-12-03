#!/usr/bin/env bash
# Runs a test ride for each pickup/drop pair against the local stack and shows what the backend does:
#   1. ends every ride still in progress (each newman run books with a fresh test driver)
#   2. books and starts a new ride with newman (the search caches the quoted Google route for 1 hour)
#   3. saves the quoted route and plots it: trip-<name>.map.html (quoted / guide points / guided / plain)
#   4. calls /ui/navigation/route as the app does, from the start of the quoted route, and records the answer
# A summary of every trip is printed at the end.
#
# Usage: ./test-trips.sh                               # the 10 trips listed below
#        ./test-trips.sh "name" plat,plon dlat,dlon     # one trip of your own
#        ./test-trips.sh -f ../examples/match-trips.txt # the trips in a file: name|plat,plon|dlat,dlon[|note]
# Outputs (logs, quotes, maps) go to ../local/trips (gitignored). Needs ../local/local.env.json
# (a copy of local.env.example.json).
# Run it from the backend nix shell, with the local stack up. Points must be inside the local OSRM
# map: lat 12.90-13.00, lon 77.55-77.65.
set -uo pipefail
cd "$(dirname "$0")"
HERE=$PWD
OUT=$HERE/../local/trips
ENV_FILE=$HERE/../local/local.env.json
mkdir -p "$OUT"
[ -f "$ENV_FILE" ] || { echo "missing $ENV_FILE: copy local.env.example.json there"; exit 1; }

NEWMAN=$(command -v newman || echo /nix/store/i2j8kprj4lda9ga6bqxyy3xgfyxk8y6f-newman-6.2.2/bin/newman)
PSQL=/nix/store/41q49skpd13xz917lymq2fnb4mdsympi-postgresql-14.24/bin/psql
DRIVER_API=http://localhost:8016/ui
export PGPASSWORD=atlas
q() { "$PSQL" -h localhost -p 5434 -U atlas_superuser -d atlas_dev -At -F '|' -c "$1"; }

TRIPS=(
  "hsr-to-domlur|12.9116,77.6389|12.9610,77.6387"
  "koramangala-to-mgroad|12.9345,77.6190|12.9756,77.6066"
  "koramangala-to-ejipura|12.9352,77.6245|12.9450,77.6300"
  "btm-to-shivajinagar|12.9166,77.6101|12.9857,77.6050"
  "jayanagar-to-richmondtown|12.9250,77.5838|12.9655,77.6010"
  "jpnagar-to-lalbagh|12.9077,77.5851|12.9507,77.5848"
  "indiranagar-to-forum|12.9784,77.6408|12.9346,77.6113"
  "basavanagudi-to-cubbonpark|12.9422,77.5738|12.9763,77.5929"
  "madiwala-to-ulsoor|12.9226,77.6174|12.9817,77.6286"
  "banashankari-to-wilsongarden|12.9255,77.5560|12.9490,77.5968"
)
[ $# -eq 3 ] && TRIPS=("$1|$2|$3")
if [ $# -eq 2 ] && [ "$1" = "-f" ]; then
  TRIP_FILE=$(cd "$(dirname "$2")" && pwd)/$(basename "$2")
  TRIPS=()
  while IFS= read -r line; do
    [[ -z $line || $line == \#* ]] && continue
    TRIPS+=("$(cut -d'|' -f1-3 <<< "$line")")
  done < "$TRIP_FILE"
fi

SUMMARY=()

end_rides_in_progress() {
  local ride driver lat lon token body result
  while IFS='|' read -r ride driver lat lon; do
    [ -z "$ride" ] && continue
    token=$(q "select token from atlas_driver_offer_bpp.registration_token where entity_id = '$driver' order by created_at desc limit 1")
    body=$(printf '{"point":{"lat":%s,"lon":%s}}' "$lat" "$lon")
    result=$(curl -s -X POST "$DRIVER_API/driver/ride/$ride/end" -H 'Content-Type: application/json' -H "token: $token" -d "$body" \
      | jq -r '.result // .errorMessage // "?"' 2>/dev/null)
    echo "   ended ride in progress $ride: $result"
  done < <(q "select r.id, r.driver_id, coalesce(tl.lat, fl.lat), coalesce(tl.lon, fl.lon)
              from atlas_driver_offer_bpp.ride r
              join atlas_driver_offer_bpp.booking b on b.id = r.booking_id
              join atlas_driver_offer_bpp.location fl on fl.id = b.from_location_id
              left join atlas_driver_offer_bpp.location tl on tl.id = b.to_location_id
              where r.status = 'INPROGRESS'")
}

for trip in "${TRIPS[@]}"; do
  IFS='|' read -r name pickup drop <<< "$trip"
  IFS=',' read -r plat plon <<< "$pickup"
  IFS=',' read -r dlat dlon <<< "$drop"
  echo
  echo "=== $name   pickup $pickup -> drop $drop"
  end_rides_in_progress

  if ! "$NEWMAN" run "$HERE/ride-in-progress.collection.json" -e "$ENV_FILE" --bail --reporters cli --reporter-cli-no-console \
       --env-var "origin_lat=$plat" --env-var "origin_lon=$plon" --env-var "dest_lat=$dlat" --env-var "dest_lon=$dlon" \
       > "$OUT/trip-$name.newman.log" 2>&1; then
    echo "   newman failed, see local/trips/trip-$name.newman.log"
    SUMMARY+=("$name|newman failed")
    continue
  fi

  rm -f "$OUT/cached-route.json"
  CACHED_ROUTE="$OUT/cached-route.json" ./find-ride.sh > "$OUT/trip-$name.ride.txt" 2>&1
  if [ ! -s "$OUT/cached-route.json" ]; then
    echo "   no cached quoted route for this ride, see local/trips/trip-$name.ride.txt"
    SUMMARY+=("$name|no quoted route")
    continue
  fi
  mv "$OUT/cached-route.json" "$OUT/trip-$name.json"

  ride=$(awk -F': *' '/^ride id/ {print $2}' "$OUT/trip-$name.ride.txt")
  token=$(awk '/^driver token/ {print $4}' "$OUT/trip-$name.ride.txt")
  echo "   ride $ride"
  plot=$(./plot-route.py "$OUT/trip-$name.json" --out "$OUT/trip-$name.map.html")
  echo "$plot" | sed 's/^/   /'

  read -r slat slon < <(jq -r 'if type == "string" then fromjson else . end | .points[0] | "\(.lat) \(.lon)"' "$OUT/trip-$name.json")
  body=$(printf '{"origin":{"lat":%s,"lon":%s},"waypoints":[{"lat":%s,"lon":%s}],"rideId":"%s"}' "$slat" "$slon" "$dlat" "$dlon" "$ride")
  resp=$(curl -s -X POST "$DRIVER_API/navigation/route" -H 'Content-Type: application/json' -H "token: $token" -d "$body")
  backend=$(echo "$resp" | jq -r '"followsSearchRoute=\(.followsSearchRoute) distance=\(.routes[0].distance)"' 2>/dev/null || echo "error: ${resp:0:200}")
  echo "   backend /navigation/route: $backend"

  guides=$(echo "$plot" | awk '/^Guide points/ {print $3}')
  picks=$(echo "$plot" | grep -o "Backend returns: .*" | sed 's/Backend returns: //')
  SUMMARY+=("$name|guide points: ${guides:-?} | map says: ${picks:-?} | backend: $backend")
done

echo
echo "================ summary ================"
for line in "${SUMMARY[@]}"; do
  IFS='|' read -r name rest <<< "$line"
  printf '%-30s %s\n' "$name" "$rest"
done
echo
echo "Maps: local/trips/trip-<name>.map.html   Backend log (decisions):"
curl -s --unix-socket "${NY_REPO:-$HERE/../../nammayatri}/data/process-compose.sock" "http://localhost/process/logs/dynamic-offer-driver-app-exe/0/5000" \
  | grep -o "NavigationRouteDecision[^\"]*" | tail -${#TRIPS[@]} | sed 's/^/   /'
