#!/usr/bin/env bash
# Prints what is needed to test the guided navigation route against the ride that is in progress.
PSQL=/nix/store/41q49skpd13xz917lymq2fnb4mdsympi-postgresql-14.24/bin/psql
REDIS=/nix/store/9hj5ginc9j8zs2cqkgr8bxxlg4rbmvb4-redis-7.2.3/bin/redis-cli
export PGPASSWORD=atlas
q() { "$PSQL" -h localhost -p 5434 -U atlas_superuser -d atlas_dev -At -F '|' -c "$1"; }

ROW=$(q "select r.id, r.driver_id, b.transaction_id, fl.lat, fl.lon, tl.lat, tl.lon
         from atlas_driver_offer_bpp.ride r
         join atlas_driver_offer_bpp.booking b on b.id = r.booking_id
         join atlas_driver_offer_bpp.location fl on fl.id = b.from_location_id
         left join atlas_driver_offer_bpp.location tl on tl.id = b.to_location_id
         where r.status = 'INPROGRESS' order by r.created_at desc limit 1")
[ -z "$ROW" ] && { echo "No ride in progress. Run the collection first."; exit 1; }
IFS='|' read -r RIDE DRIVER TXN FLAT FLON TLAT TLON <<< "$ROW"
TOKEN=$(q "select token from atlas_driver_offer_bpp.registration_token where entity_id = '$DRIVER' order by created_at desc limit 1")

echo "ride id        : $RIDE"
echo "driver id      : $DRIVER"
echo "transaction id : $TXN"
echo "driver token   : $TOKEN   <- use this in Swagger, not the old test token"
echo "pickup  lat,lon: $FLAT, $FLON"
echo "drop    lat,lon: $TLAT, $TLON"
echo
echo "== cached route (Redis) =="
# The quote may be in the standalone Redis or in the cluster. A scan only sees the keys of the node it
# runs on, and the cluster spreads keys over several nodes, so every cluster node is scanned.
PATTERN="*Driver:Search:Request:$TXN*"
PORTS="6379 $("$REDIS" -p 30001 cluster nodes 2>/dev/null | awk '{split($2, a, "[:@]"); print a[2]}')"
KEYS=""
for port in $PORTS; do
  KEYS=$("$REDIS" -p "$port" --scan --pattern "$PATTERN" 2>/dev/null | head -1)
  [ -n "$KEYS" ] && { echo "redis port: $port"; echo "key: $KEYS"; VALUE=$("$REDIS" -c -p "$port" GET "$KEYS" 2>/dev/null); break; }
done
[ -z "$KEYS" ] && { echo "No cached route found for this ride (expired, or stored under another key)."; exit 0; }
SAVE_TO=${CACHED_ROUTE:-$(dirname "$0")/../local/cached-route.json}
mkdir -p "$(dirname "$SAVE_TO")"
printf '%s' "$VALUE" > "$SAVE_TO" && echo "saved: $SAVE_TO  (plot it: ./plot-route.py $SAVE_TO)"
python3 - "$VALUE" <<'PY'
import json, sys
try:
    d = json.loads(sys.argv[1])
    if isinstance(d, str): d = json.loads(d)
    pts = d.get("points") or []
    print("points:", len(pts), "| distance:", d.get("distance"), "| duration:", d.get("duration"))
    if pts:
        first, last = pts[0], pts[-1]
        print("first point:", first)
        print("last point :", last)
        print()
        print("Swagger body (guided, driver at the route start):")
        print(json.dumps({"origin": {"lat": first["lat"], "lon": first["lon"]}, "waypoints": [{"lat": last["lat"], "lon": last["lon"]}]}))
except Exception as e:
    print("could not read the cached value:", e); print(sys.argv[1][:300])
PY
