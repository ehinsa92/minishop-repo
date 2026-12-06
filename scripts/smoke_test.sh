#!/usr/bin/env bash
# End-to-end check of a running MiniShop using curl.
#
#   ./scripts/smoke_test.sh
#
# Point it at another deployment by setting the URLs, for example:
#   WEB_URL=http://34.1.2.3 NOTIFIER_URL=http://34.1.2.4 ./scripts/smoke_test.sh
#
# Needs curl, jq and python3. The websocket check also needs
#   pip install "python-socketio[client]"

AUTH_URL=${AUTH_URL:-http://localhost:5001}
CATALOG_URL=${CATALOG_URL:-http://localhost:5002}
ORDERS_URL=${ORDERS_URL:-http://localhost:5003}
NOTIFIER_URL=${NOTIFIER_URL:-http://localhost:5004}
WEB_URL=${WEB_URL:-http://localhost:5000}
ADMIN_EMAIL=${ADMIN_EMAIL:-admin@minishop.local}
ADMIN_PASSWORD=${ADMIN_PASSWORD:-admin123}

passes=0
fails=0

pass() { echo "PASS  $1"; passes=$((passes + 1)); }
fail() { echo "FAIL  $1"; fails=$((fails + 1)); }

# expect <description> <actual> <expected>
expect() {
  if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (got '$2', wanted '$3')"; fi
}

# status code only
code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }

# value of the X-Cache response header
xcache() { curl -s -D - -o /dev/null "$1" | tr -d '\r' | awk 'tolower($1) == "x-cache:" {print $2}'; }

json() { curl -s -H 'Content-Type: application/json' "$@"; }

echo "== MiniShop smoke test =="

# --- health ---
ok=yes
for url in "$AUTH_URL" "$CATALOG_URL" "$ORDERS_URL" "$NOTIFIER_URL" "$WEB_URL"; do
  [ "$(code "$url/health")" = 200 ] || { ok=no; echo "      $url/health is down"; }
done
expect "all /health endpoints return 200" "$ok" yes
if [ "$ok" = no ]; then
  echo "Can't reach every service, so stopping here. Check the URLs above."
  exit 1
fi

# --- auth ---
EMAIL="smoke$(date +%s)$RANDOM@example.com"
PASSWORD="smokepass1"

status=$(code -X POST "$AUTH_URL/register" -H 'Content-Type: application/json' \
  -d "{\"email\": \"$EMAIL\", \"password\": \"$PASSWORD\"}")
expect "register a new customer" "$status" 201

TOKEN=$(json -X POST "$AUTH_URL/login" -d "{\"email\": \"$EMAIL\", \"password\": \"$PASSWORD\"}" | jq -r '.token // empty')
if [ -n "$TOKEN" ]; then pass "customer login returns a token"; else fail "customer login returns a token"; fi

me=$(curl -s "$AUTH_URL/me" -H "Authorization: Bearer $TOKEN" | jq -r '.email')
expect "/me returns the logged in user" "$me" "$EMAIL"

ADMIN_TOKEN=$(json -X POST "$AUTH_URL/login" -d "{\"email\": \"$ADMIN_EMAIL\", \"password\": \"$ADMIN_PASSWORD\"}" | jq -r '.token // empty')
if [ -n "$ADMIN_TOKEN" ]; then pass "admin login returns a token"; else fail "admin login returns a token (check ADMIN_EMAIL/ADMIN_PASSWORD)"; fi

# --- access control ---
NEW_PRODUCT='{"name": "Smoke Test Widget", "description": "made by smoke_test.sh", "price": 5.00, "stock": 10}'

status=$(code -X POST "$CATALOG_URL/products" -H 'Content-Type: application/json' -d "$NEW_PRODUCT")
expect "POST /products with no token is 401" "$status" 401

status=$(code -X POST "$CATALOG_URL/products" -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $TOKEN" -d "$NEW_PRODUCT")
expect "POST /products as a customer is 403" "$status" 403

status=$(code "$ORDERS_URL/orders")
expect "GET /orders with no token is 401" "$status" 401

PID=$(json -X POST "$CATALOG_URL/products" -H "Authorization: Bearer $ADMIN_TOKEN" -d "$NEW_PRODUCT" | jq -r '.id // empty')
if [ -n "$PID" ]; then pass "POST /products as admin is 201 (product $PID)"; else fail "POST /products as admin is 201"; fi

# --- cache ---
# adding the product above cleared products:all, so the first read is a miss
expect "GET /products first call is a cache MISS" "$(xcache "$CATALOG_URL/products")" MISS
expect "GET /products second call is a cache HIT" "$(xcache "$CATALOG_URL/products")" HIT

# --- order + kafka ---
before=$(curl -s "$NOTIFIER_URL/admin/summary" -H "Authorization: Bearer $ADMIN_TOKEN" | jq -r '.orders_total // 0')

status=$(code -X POST "$ORDERS_URL/orders" -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $TOKEN" -d "{\"items\": [{\"product_id\": $PID, \"quantity\": 1}]}")
expect "customer places an order" "$status" 201

stock=$(curl -s "$CATALOG_URL/products/$PID" | jq -r '.stock')
expect "order reduced the stock from 10 to 9" "$stock" 9

status=$(code -X POST "$ORDERS_URL/orders" -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $TOKEN" -d "{\"items\": [{\"product_id\": $PID, \"quantity\": 1000}]}")
expect "ordering more than the stock is 409" "$status" 409

# the event goes orders -> kafka -> notifier, so give it a few seconds
after=$before
for i in $(seq 1 15); do
  after=$(curl -s "$NOTIFIER_URL/admin/summary" -H "Authorization: Bearer $ADMIN_TOKEN" | jq -r '.orders_total // 0')
  [ "$after" -gt "$before" ] && break
  sleep 1
done
if [ "$after" -gt "$before" ]; then
  pass "notifier orders_total went up ($before -> $after), so Kafka works"
else
  fail "notifier orders_total did not go up (still $after)"
fi

# --- websockets ---
ws_out=$(NOTIFIER_URL=$NOTIFIER_URL ORDERS_URL=$ORDERS_URL ADMIN_TOKEN=$ADMIN_TOKEN \
  CUSTOMER_TOKEN=$TOKEN PRODUCT_ID=$PID python3 "$(dirname "$0")/ws_check.py" 2>&1)
echo "$ws_out"
passes=$((passes + $(echo "$ws_out" | grep -c '^PASS')))
fails=$((fails + $(echo "$ws_out" | grep -c '^FAIL')))

# --- stats ---
count=$(curl -s "$CATALOG_URL/admin/stats" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.endpoints["GET /products"].count // 0')
if [ "$count" -gt 0 ]; then pass "catalog /admin/stats counts GET /products ($count)"; else fail "catalog /admin/stats counts GET /products"; fi

status=$(code "$ORDERS_URL/admin/stats" -H "Authorization: Bearer $TOKEN")
expect "/admin/stats as a customer is 403" "$status" 403

# --- web ---
expect "web home page loads" "$(code "$WEB_URL/")" 200

# --- clean up ---
status=$(code -X DELETE "$CATALOG_URL/products/$PID" -H "Authorization: Bearer $ADMIN_TOKEN")
expect "admin deletes the test product" "$status" 200

echo
echo "$passes passed, $fails failed"
[ "$fails" -eq 0 ]
