#!/bin/bash
# Upgrade test: writes data with OLD, starts NEW on the same database, feeds and redis,
# then checks that the data is still there and the pages render.
#   smoke-test.sh NEW [OLD]
set -euo pipefail
new=${1:?usage: smoke-test.sh NEW [OLD]}
old=${2:-ghcr.io/arska/emoncms:latest}
hub=dockerhub.vshn.net/library
id=emoncms-test-$$
tmp=$(mktemp -d)
cleanup() {
  [ $? -eq 0 ] || docker logs --tail 40 "$id" 2>&1 || true
  docker rm -fv "$id" "$id-db" "$id-redis" >/dev/null 2>&1 || true
  docker volume rm "$id" >/dev/null 2>&1 || true
  docker network rm "$id" >/dev/null 2>&1 || true
  rm -rf "$tmp"
}
trap cleanup EXIT
fail() { echo "FAIL: $*"; exit 1; }

docker network create "$id" >/dev/null
docker run -d --name "$id-db" --network "$id" --tmpfs /var/lib/mysql \
  -e MARIADB_ROOT_PASSWORD=test -e MARIADB_DATABASE=emoncms "$hub/mariadb:11" >/dev/null
docker run -d --name "$id-redis" --network "$id" "$hub/redis:8-alpine" >/dev/null
for _ in $(seq 60); do
  docker exec "$id-db" healthcheck.sh --connect --innodb_initialized >/dev/null 2>&1 && break
  sleep 1
done

start() {
  docker rm -f "$id" >/dev/null 2>&1 || true
  # Random UID in group 0, like OpenShift
  docker run -d --name "$id" --network "$id" --user 1000650000:0 -v "$id:/var/opt/emoncms" \
    -p 127.0.0.1::8080 -e MYSQL_HOST="$id-db" -e MYSQL_USER=root -e MYSQL_PASSWORD=test \
    -e REDIS_ENABLED=true -e REDIS_HOST="$id-redis" -e REDIS_PORT=6379 "$1" >/dev/null
  url=http://$(docker port "$id" 8080 | head -1)
  for _ in $(seq 60); do curl -sf -o /dev/null "$url/" && return; sleep 1; done
  fail "$1 does not answer"
}
post() { local path=$1; shift; curl -sS -b "$tmp/jar" -c "$tmp/jar" "$url/$path" "$@"; }

echo "== $old: write data"
start "$old"
login=(-d username=smoketest -d "password=Aa1-$(openssl rand -hex 8)")
post user/register.json "${login[@]}" -d email=smoke@example.com -d timezone=UTC | grep -q '"success":true' || fail register
keys=$(post user/auth.json "${login[@]}")
write=$(jq -r .apikey_write <<<"$keys") read=$(jq -r .apikey_read <<<"$keys")
[ ${#read} -eq 32 ] || fail "no API key: $keys"
feed=$(post feed/create.json -G -d "apikey=$write&tag=test&name=power&engine=5" --data-urlencode 'options={"interval":10}' | jq -r .feedid)
now=$(($(date +%s) / 10 * 10))
for i in 3 2 1 0; do
  post feed/insert.json -G -d "apikey=$write&id=$feed&time=$((now - i * 10))&value=$((1000 + i))" >/dev/null
done

value() { post "feed/list.json?apikey=$read" | jq -r ".[] | select(.id == ($feed | tostring) or .id == $feed) | .value"; }
[ "$(value)" = 1000 ] || fail "old version did not store the feed"

echo "== $new: upgrade"
start "$new"
docker exec "$id" grep '"version"' version.json Modules/{graph,dashboard,app}/module.json
docker exec "$id" php scripts/emoncms-cli admin:dbupdate | grep -q 'No migrations to run' || fail "database not migrated at startup"
[ "$(value)" = 1000 ] || fail "feed value lost"
points=$(post "feed/data.json?apikey=$read&id=$feed&start=$(((now - 30) * 1000))&end=$((now * 1000))&interval=10" | jq -c 'map(.[1])')
[[ $points == '[1003,1002,1001'* ]] || fail "history lost: $points"
# IoTaWatt writes this way, evcc and Home Assistant read feed/list.json
post "input/post?apikey=$write&node=test&fulljson=%7B%22L1%22:42%7D" | grep -qiE 'ok|true' || fail "input/post"
post "input/list.json?apikey=$read" | grep -q '"L1"' || fail "input not stored"
post "user/getuuid.json?apikey=$read" | grep -q true || fail getuuid

# Some paths skip the Google login, so a second q must not lead to another page
for q in q %71 q%00; do
  code=$(post "input/get?$q=user/login" -o /dev/null -w '%{http_code}')
  [ "$code" = 400 ] || fail "input/get?$q=user/login: HTTP $code"
done

rm -f "$tmp/jar"
post user/login.json "${login[@]}" | grep -q '"success":true' || fail "login with the old password"
for page in feed/view input/view "graph/$feed" dashboard/list app/view user/view; do
  code=$(post "$page" -L -o "$tmp/page" -w '%{http_code}')
  [ "$code" = 200 ] || fail "$page: HTTP $code"
  # emoncms answers 200 with a PHP error in the body
  ! grep -E ' on line (<b>)?[0-9]+' "$tmp/page" || fail "$page: PHP error"
  [ "$(wc -c <"$tmp/page")" -gt 2000 ] || fail "$page: page is almost empty"
  echo "ok $page"
done
echo "PASS: $old -> $new"
