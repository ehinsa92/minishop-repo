# MiniShop

MiniShop is a small online store split into microservices. Customers browse
products, add them to a cart and check out. Admins manage the catalog, look at
per-endpoint usage stats, and watch orders come in live on a dashboard.

Microservices Final Project. It's built with Flask and gunicorn,
MariaDB, Redis and Kafka, runs locally with Docker Compose, and deploys to
Google Kubernetes Engine (GKE Autopilot).

- [Architecture](#architecture)
- [Run it locally](#run-it-locally-docker-compose)
- [Deploy to GKE](#deploy-to-gke)
- [API reference](#api-reference)
- [Use cases with curl](#use-cases-with-curl)
- [Kafka and websockets](#kafka-and-websockets)
- [Usage stats, caching and logging](#usage-stats)
- [Load test](#load-test)
- [Known limitations](#known-limitations)

## Architecture

```mermaid
flowchart LR
    browser([Browser])

    subgraph app [Docker Compose or GKE]
        web["web :5000<br/>Flask + Jinja pages"]
        auth["auth :5001<br/>users, JWT"]
        catalog["catalog :5002<br/>products, stock"]
        orders["orders :5003<br/>checkout"]
        notifier["notifier :5004<br/>Socket.IO"]
        db[("MariaDB :3306<br/>auth_db, catalog_db, orders_db")]
        redis[("Redis :6379<br/>cache, stats, order summary")]
        kafka{{"Kafka :9092<br/>topic: orders"}}
    end

    browser -- "HTTP pages" --> web
    browser -- "websocket (admins only)" --> notifier
    web -- REST --> auth
    web -- REST --> catalog
    web -- REST --> orders
    web -- "REST /admin/*" --> notifier
    orders -- "REST + X-Internal-Key" --> catalog
    orders -- "publish order_created" --> kafka
    kafka -- consume --> notifier
    auth --> db
    catalog --> db
    orders --> db
    catalog -- "cache-aside" --> redis
    notifier -- "orders_total, revenue" --> redis
```

Every service also writes its usage stats to Redis (not drawn, to keep the
picture readable).

| Service | Port | What it does | Storage |
|---|---|---|---|
| web | 5000 | The website. Server-rendered pages, keeps the JWT and cart in the session cookie | none |
| auth | 5001 | Register, login, issues JWTs (HS256, 1 hour) | `auth_db` |
| catalog | 5002 | Products and stock, Redis cache for reads | `catalog_db`, Redis |
| orders | 5003 | Places orders, takes stock from catalog, publishes to Kafka | `orders_db` |
| notifier | 5004 | Reads Kafka, keeps running totals, pushes orders to admins over websockets | Redis |
| MariaDB | 3306 | One server holding the three service databases | `db-data` volume (1Gi disk on GKE) |
| Redis | 6379 | Catalog cache, usage stats, notifier totals | `redis-data` volume (none on GKE) |
| Kafka | 9092 | Topic `orders` (9093 is its KRaft controller port, used only by Kafka itself) | container only (emptyDir on GKE) |

The ports are the same in Compose and on GKE. In Compose, 5000 to 5004 are
also published on your machine, while MariaDB, Redis and Kafka are only
reachable inside the Compose network. On GKE, web and notifier get public
LoadBalancer IPs on port 80, which forward to 5000 and 5004; everything else
is only reachable inside the cluster.

**How placing an order works:**

1. The browser posts the cart to web, which calls `POST /orders` with the user's JWT.
2. orders looks up each product in catalog to get its current name and price.
3. For each item, orders calls catalog's internal decrement endpoint. That is one
   atomic `UPDATE ... WHERE stock >= qty`, so two shoppers can't both buy the last one.
4. If any item is short, orders gives back the stock it already took and returns 409.
5. orders saves the order and its items (with a price snapshot) in one transaction.
6. It publishes an `order_created` event to Kafka and returns 201.
7. notifier picks the event up, updates the totals in Redis, and emits it to every
   admin connected to `/admin/live`.

**Access control.** auth signs a JWT with `sub` (user id), `email`, `role` and a
1 hour expiry. Every service checks tokens itself with the shared `JWT_SECRET`
(`common/auth_utils.py`), so there's no extra call to auth per request. A missing
or bad token gets **401**; a valid token with the wrong role gets **403**.
orders calls catalog's internal endpoint with an `X-Internal-Key` header instead
of a user token.

## Run it locally (Docker Compose)

Needs Docker Desktop (or Docker Engine with the compose plugin).

```bash
cp .env.example .env
docker compose up --build
```

Open http://localhost:5000 and log in as the admin from `.env`
(`admin@minishop.local` / `admin123` by default), or register a customer.
12 sample products are added on first start.

> **macOS:** port 5000 is used by AirPlay Receiver. Either turn that off in
> System Settings, or run on another port:
> `WEB_PORT=8000 docker compose up --build` and open http://localhost:8000.

Every API is also published on the host, so you can call them directly:
auth on 5001, catalog on 5002, orders on 5003, notifier on 5004.

Useful commands:

```bash
docker compose ps                     # what's running and healthy
docker compose logs -f orders         # follow one service's logs
docker compose down                   # stop (keeps the database)
docker compose down -v                # stop and wipe the database and Redis
```

### Smoke test

`scripts/smoke_test.sh` checks the whole system end to end with curl and prints
PASS or FAIL for each check. It covers: register, login, `/me`, 401 and 403
cases, admin creating a product, cache MISS then HIT, placing an order and
checking the stock went down, a 409 for too much quantity, the notifier total
going up (the Kafka path), the websocket check, and `/admin/stats`.

```bash
pip install "python-socketio[client]"      # for the websocket part
./scripts/smoke_test.sh                     # add WEB_URL=http://localhost:8000 if you changed WEB_PORT
```

It needs `curl`, `jq` and `python3`. The URLs and the admin login can be changed
with `AUTH_URL`, `CATALOG_URL`, `ORDERS_URL`, `NOTIFIER_URL`, `WEB_URL`,
`ADMIN_EMAIL` and `ADMIN_PASSWORD`.

## Deploy to GKE

Needs the `gcloud` CLI (with `gke-gcloud-auth-plugin`), `kubectl`, Docker with
`buildx`, and `envsubst` (`brew install gettext` on a Mac; Cloud Shell has it).
Run everything from the repo folder, in one terminal window, because the
`export`s only last for that window.

```bash
# 1. cluster and image registry (one time)
gcloud container clusters create-auto minishop --region us-central1
gcloud container clusters get-credentials minishop --region us-central1
gcloud artifacts repositories create minishop-repo \
    --repository-format=docker --location=us-central1
gcloud auth configure-docker us-central1-docker.pkg.dev

# 2. build the five images for linux/amd64 and push them (tag v1)
export REGISTRY=us-central1-docker.pkg.dev/$(gcloud config get-value project)/minishop-repo
./scripts/build_push.sh

# 3. secrets (pick your own; JWT_SECRET should be 32+ characters)
export DB_PASSWORD=$(openssl rand -hex 16) DB_ROOT_PASSWORD=$(openssl rand -hex 16)
export JWT_SECRET=$(openssl rand -hex 32) INTERNAL_KEY=$(openssl rand -hex 32)
export SECRET_KEY=$(openssl rand -hex 32)
export ADMIN_EMAIL=admin@minishop.local ADMIN_PASSWORD='choose-one'

# 4. deploy
./scripts/deploy.sh                 # WITH_HPA=yes ./scripts/deploy.sh to add autoscaling
kubectl get pods -w                 # wait until everything is Running and 1/1
kubectl get svc web                 # EXTERNAL-IP is the website (port 80)
```

`deploy.sh` creates the Kubernetes Secret straight from those env vars (nothing
secret is written to disk) and fills `${REGISTRY}` and `${TAG}` into the YAML
with `envsubst`. Then it applies everything and waits for the notifier's
LoadBalancer IP. Last, it writes that IP into the ConfigMap as
`NOTIFIER_PUBLIC_URL` so the live page knows where to open the websocket, and
restarts web. `DRY_RUN=yes ./scripts/deploy.sh` only validates.

Keep the secret values somewhere if you'll redeploy later. MariaDB keeps the
password it was first created with, so re-running with a new `DB_PASSWORD`
locks the services out.

**What runs in the cluster** (`k8s/`): MariaDB (1 replica, 1Gi PVC, `Recreate`),
Redis, a single-node Kafka (KRaft, emptyDir), auth / catalog / orders / web with
2 replicas each, and notifier with exactly 1. Only web and notifier are
`LoadBalancer` Services; everything else is `ClusterIP` and reached by Service
name (`http://catalog:5002`, `mariadb`, `redis`, `kafka:9092`; the notifier is
just `http://notifier`, since its Service listens on port 80). Every pod has
`enableServiceLinks: false`, because otherwise the Service called `kafka` adds a
`KAFKA_PORT` variable that breaks the Kafka image (the same happens with
`REDIS_PORT`). `k8s/hpa.yaml` (optional) scales catalog and web between 1 and 5
pods at 50% CPU.

**Smoke test against GKE.** Only web and notifier are public, so forward the
other three first:

```bash
kubectl port-forward svc/auth 5001:5001 &
kubectl port-forward svc/catalog 5002:5002 &
kubectl port-forward svc/orders 5003:5003 &
WEB_URL=http://<web-ip> NOTIFIER_URL=http://<notifier-ip> \
  ADMIN_PASSWORD=<yours> ./scripts/smoke_test.sh
```

### Cost and cleanup

With these resource requests the cluster costs roughly $3 to $4 per day while it
runs (pods plus two load balancers; the Autopilot cluster fee is covered by
GKE's free tier for one cluster). That's well inside the $300 free trial credit,
but it keeps going until you delete it. Setting a budget alert under
*Billing > Budgets & alerts* is a good idea.

```bash
gcloud container clusters delete minishop --region us-central1
gcloud artifacts repositories delete minishop-repo --location us-central1   # optional
```

## API reference

Requests and responses are JSON. "Customer" means any logged-in user, sent as
`Authorization: Bearer <token>`. Every service has `GET /health` (no auth,
returns `{"status": "ok"}`) and `GET /admin/stats` (admin, see
[usage stats](#usage-stats)).

### auth (port 5001)

| Method | Path | Who | Body | Response |
|---|---|---|---|---|
| POST | `/register` | anyone | `{email, password}` (6+ chars) | **201** `{id, email, role}`; 400 bad input; 409 email taken |
| POST | `/login` | anyone | `{email, password}` | **200** `{token}`; 401 wrong email or password |
| GET | `/me` | customer | | `{id, email, role}` from the token |
| GET | `/admin/users` | admin | | list of `{id, email, role, created_at}` |

### catalog (port 5002)

| Method | Path | Who | Body | Response |
|---|---|---|---|---|
| GET | `/products` | anyone | | list of products; header `X-Cache: HIT`, `MISS` or `BYPASS` |
| GET | `/products/<id>` | anyone | | one product (cached the same way); 404 |
| POST | `/products` | admin | `{name, price, description?, stock?, image_url?}` | **201** the new product; 400 |
| PUT | `/products/<id>` | admin | any of the fields above | **200** the updated product; 400; 404 |
| DELETE | `/products/<id>` | admin | | **200** `{deleted: id}`; 404 |
| POST | `/internal/products/<id>/decrement` | `X-Internal-Key` header | `{quantity}` (negative puts stock back) | **200**; 409 not enough stock; 401 bad key |

A product looks like
`{"id": 1, "name": "Ceramic Coffee Mug", "description": "...", "price": 12.99, "stock": 240, "image_url": "..."}`.

### orders (port 5003)

| Method | Path | Who | Body | Response |
|---|---|---|---|---|
| POST | `/orders` | customer | `{items: [{product_id, quantity}]}` | **201** the order; 400 bad items; 404 unknown product; 409 not enough stock; 503 catalog down |
| GET | `/orders` | customer | | your orders, newest first (an admin sees everyone's) |

An order looks like
`{"created_at": "2026-12-03T02:43:16", "items": [{"name": "Ceramic Coffee Mug", "price": 12.99, "product_id": 1, "quantity": 2}], "order_id": 7, "total": 25.98, "user_email": "..."}`
(Flask sorts the keys).

### notifier (port 5004)

| Method | Path | Who | Response |
|---|---|---|---|
| GET | `/admin/summary` | admin | `{orders_total, revenue}` since Redis was last emptied |
| Socket.IO | `/socket.io/` | admin | connect with `auth: {token}`; receives `order_created` events. Non-admins are refused. |

### web (port 5000)

| Page | Who | What |
|---|---|---|
| `/` | anyone | product grid |
| `/product/<id>` | anyone | product details, add to cart |
| `/register`, `/login`, `/logout` | anyone | accounts (register logs you straight in) |
| `/cart` | anyone | view, change quantities, remove items |
| `/checkout` | customer | review and place the order |
| `/orders` | customer | order history (admins see all orders) |
| `/admin/products` | admin | add, edit and delete products |
| `/admin/stats` | admin | usage stats tables for all five services |
| `/admin/live` | admin | live order feed over websockets |

The footer of every page shows the `X-Cache` value from the last catalog call,
so you can watch the cache work while clicking around.

## Use cases with curl

These use the local ports and `jq`. On GKE, port-forward first (see above).

**1. Register and log in**

```bash
curl -s -X POST localhost:5001/register -H 'Content-Type: application/json' \
  -d '{"email": "sam@example.com", "password": "secret12"}'
# {"email":"sam@example.com","id":3,"role":"customer"}      (status 201)

TOKEN=$(curl -s -X POST localhost:5001/login -H 'Content-Type: application/json' \
  -d '{"email": "sam@example.com", "password": "secret12"}' | jq -r .token)

curl -s localhost:5001/me -H "Authorization: Bearer $TOKEN"
# {"email":"sam@example.com","id":3,"role":"customer"}
```

**2. Browse products and see the cache**

```bash
curl -s -D - -o /dev/null localhost:5002/products | grep X-Cache    # X-Cache: MISS (read MariaDB)
curl -s -D - -o /dev/null localhost:5002/products | grep X-Cache    # X-Cache: HIT  (served from Redis)
curl -s localhost:5002/products/1 | jq -c '{name, price, stock}'
# {"name":"Ceramic Coffee Mug","price":12.99,"stock":240}
```

(If something already loaded the list in the last minute, the first call is a
HIT too.)

Entries live for `CACHE_TTL` seconds (60) and are deleted whenever a product or
its stock changes.

**3. Admin adds a product (and a customer can't)**

```bash
ADMIN=$(curl -s -X POST localhost:5001/login -H 'Content-Type: application/json' \
  -d '{"email": "admin@minishop.local", "password": "admin123"}' | jq -r .token)

curl -s -X POST localhost:5002/products -H "Authorization: Bearer $ADMIN" \
  -H 'Content-Type: application/json' \
  -d '{"name": "Wool Socks", "price": 8.50, "stock": 40, "description": "Warm."}'
# {"description":"Warm.","id":13,"image_url":"https://placehold.co/400x300?text=Wool+Socks",
#  "name":"Wool Socks","price":8.5,"stock":40}

curl -s -o /dev/null -w '%{http_code}\n' -X POST localhost:5002/products \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"name": "x", "price": 1}'
# 403   (customer)
curl -s -o /dev/null -w '%{http_code}\n' -X POST localhost:5002/products \
  -H 'Content-Type: application/json' -d '{"name": "x", "price": 1}'
# 401   (no token)
```

**4. Check out**

```bash
curl -s -X POST localhost:5003/orders -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"items": [{"product_id": 1, "quantity": 2}, {"product_id": 4, "quantity": 1}]}'
# {"created_at":"2026-12-03T02:43:16","items":[{"name":"Ceramic Coffee Mug","price":12.99,
#  "product_id":1,"quantity":2},{"name":"Spiral Notebook",...}],"order_id":5,"total":32.73,
#  "user_email":"sam@example.com"}

curl -s localhost:5003/orders -H "Authorization: Bearer $TOKEN" | jq '.[0].total'
# 32.73

curl -s -X POST localhost:5003/orders -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"items": [{"product_id": 1, "quantity": 99999}]}'
# {"error":"not enough stock for Ceramic Coffee Mug"}      (status 409)
```

**5. Usage stats and the live summary**

```bash
curl -s localhost:5002/admin/stats -H "Authorization: Bearer $ADMIN" | jq
# {
#   "endpoints": {
#     "GET /products": {"avg_ms": 2.9, "count": 3, "errors": 0},
#     "POST /products": {"avg_ms": 11.4, "count": 3, "errors": 2},
#     ...
#   },
#   "service": "catalog"
# }

curl -s localhost:5004/admin/summary -H "Authorization: Bearer $ADMIN"
# {"orders_total": 5, "revenue": 131.4}
```

## Kafka and websockets

**Kafka** connects orders to notifier without them knowing about each other.
After an order is saved, orders publishes this to the topic `orders`:

```json
{"event": "order_created", "order_id": 5, "user_email": "sam@example.com", "total": 32.73,
 "items": [{"product_id": 1, "name": "Ceramic Coffee Mug", "price": 12.99, "quantity": 2}],
 "created_at": "2026-12-03T02:43:16"}
```

The producer is created the first time it's needed, with a 2 second limit. If
Kafka is down the order is still saved and returned as 201, and a warning is
logged. notifier runs a background thread with a `KafkaConsumer` (group
`notifier`). If Kafka isn't reachable it waits 5 seconds and tries again, so the
service starts fine without it. For each event it does
`HINCRBY shop:summary orders_total 1` and `HINCRBYFLOAT shop:summary revenue <total>`
in Redis, then emits it over Socket.IO.

**Websockets.** notifier runs Flask-SocketIO in threading mode under
`gunicorn -k gthread --threads 50 -w 1`. When a browser connects it has to send
its JWT in the Socket.IO `auth` payload. notifier checks it with the same
`common/auth_utils.py` and refuses the connection unless the role is admin.
Admins join the room `admins`, and every `order_created` event goes to that room.

notifier always runs as **one process with one replica**, in both Compose and
Kubernetes (where it also uses the `Recreate` strategy). The websocket sessions
live in that process's memory, so with one copy there's no need for sticky
sessions or a shared message queue between copies.

**Watching the live feed:**

1. Log in as the admin and open **Live** (`/admin/live`). The status should say
   *connected*, with the current order count and revenue.
2. In a private window, log in as a customer and buy something.
3. The order appears at the top of the admin's list with a short green
   highlight, and the totals go up.

`scripts/ws_check.py` does the same thing from the command line (it's part of
the smoke test).

## Usage stats

`common/stats.py` adds a `before_request` and `after_request` hook to every
Flask app. For each request except `/health` it records three Redis hashes
under the endpoint's URL rule, for example `GET /products/<int:product_id>`, so
all product ids count as one endpoint:

| Key | Updated with | Meaning |
|---|---|---|
| `stats:<service>:count` | `HINCRBY` | number of requests |
| `stats:<service>:ms` | `HINCRBYFLOAT` | total milliseconds (average = ms / count) |
| `stats:<service>:errors` | `HINCRBY` | responses with status 400 or higher |

Every service serves its own numbers at `GET /admin/stats` (admin only). The web
page `/admin/stats` collects all five into tables. If Redis is down the request
still succeeds and that process stops trying Redis for 10 seconds, so the outage
doesn't slow every request down.

## Caching

catalog uses cache-aside with Redis:

- `GET /products` uses key `products:all`; `GET /products/<id>` uses `product:<id>`.
  Values are the JSON response, kept for `CACHE_TTL` seconds (default 60).
- On a hit the response comes straight from Redis with `X-Cache: HIT`. On a miss
  catalog reads MariaDB, stores the result and answers with `X-Cache: MISS`.
- Creating, updating or deleting a product, and every stock change, delete
  `products:all` and that product's key.
- `CACHE_ENABLED=false` skips Redis completely (`X-Cache: BYPASS`). This is used
  for the load test comparison:
  `CACHE_ENABLED=false docker compose up -d catalog`.
- If Redis fails, catalog falls back to MariaDB.

## Logging

Every service logs to stdout, which is where `docker compose logs` and
`kubectl logs` read from, and GKE sends it to Cloud Logging automatically.

- **Access log**: gunicorn writes one line per request: time, client, request,
  status, and how long it took.
- **Application log**: Python `logging` at INFO. Examples: orders logs each new
  order and its Kafka publish, and notifier logs admin websocket connections and
  pushes. Problems are logged as warnings: Kafka unreachable, Redis down, a
  failed stock call.

Following one order through the system:

```bash
docker compose logs -f web orders notifier        # locally
kubectl logs -f deploy/orders                     # on GKE (one pod)
kubectl logs -l app=orders --prefix --tail=50     # on GKE (all orders pods)
```

## Load test

`loadtest/` uses [Locust](https://locust.io) against the web service, so each
simulated click goes through the whole system (web, then auth, catalog, orders,
Kafka). Each simulated user waits 0.5 to 1.5 seconds between actions:

- 70% load the home page (product list from catalog)
- 25% open a random product page (ids 1 to 12)
- 5% log in, add one item to the cart and check out

`run_matrix.sh HOST LABEL` runs 10, 50, 100 and 200 users for 90 seconds each
(spawn rate 10 per second). It throws away the ramp-up numbers
(`--reset-stats`) and saves CSVs to `loadtest/results/<LABEL>_<users>_*`.
`summarize.py` prints a markdown table and draws `loadtest/results/p95_latency.png`
with one line per label.

```bash
pip install -r loadtest/requirements.txt

# cache on
./loadtest/run_matrix.sh http://localhost:5000 compose-cache
# cache off, for comparison
CACHE_ENABLED=false docker compose up -d catalog
./loadtest/run_matrix.sh http://localhost:5000 compose-nocache
docker compose up -d catalog          # cache back on

# against GKE: use the web EXTERNAL-IP
./loadtest/run_matrix.sh http://<web-ip> gke-cache

python3 loadtest/summarize.py
```

On GKE, turn the cache off with
`kubectl set env deployment/catalog CACHE_ENABLED=false` and back on with
`CACHE_ENABLED=true`.

### Results

These runs used Docker Compose on one laptop (Apple Silicon, 10 cores): all eight
containers and Locust shared the same machine, so treat the numbers as relative.
Cache on vs. cache off is the only difference between the two labels.

| label | users | requests/s | median ms | p95 ms | failures |
|---|---:|---:|---:|---:|---:|
| local-cache | 10 | 10.6 | 11 | 69 | 0 of 946 |
| local-cache | 50 | 54.4 | 10 | 140 | 0 of 4632 |
| local-cache | 100 | 104.6 | 18 | 170 | 0 of 8375 |
| local-cache | 200 | 137.5 | 500 | 1100 | 0 of 9632 |
| local-nocache | 10 | 10.4 | 27 | 120 | 0 of 931 |
| local-nocache | 50 | 52.3 | 24 | 160 | 0 of 4455 |
| local-nocache | 100 | 77.0 | 350 | 840 | 0 of 6168 |
| local-nocache | 200 | 71.3 | 1700 | 3500 | 0 of 4993 |

![p95 response time as users increase](loadtest/results/p95_latency.png)

What the numbers show:

- **With the cache, throughput grows with the load up to 100 users**
  (10.6 to 54 to 105 requests per second, roughly one per user per second, which
  is what the wait time allows). p95 stays under 200 ms, so the system keeps up.
- **Without the cache it stops scaling at about 75 requests per second.** Every page
  reads MariaDB, so at 100 users p95 is about 5x higher (840 ms vs 170 ms). At
  200 users throughput even drops (71 per second) and p95 reaches 3.5 seconds.
  The cache roughly doubles what the same hardware can serve.
- **At 200 users, even the cached setup saturates on a laptop** (p95 1.1 s,
  137 per second instead of about 200). The likely limit is web: here it is one
  container with two sync gunicorn workers, each waiting on its calls to
  catalog. On GKE web runs 2 replicas, and with `hpa.yaml` it can grow to 5.
- **No failed requests** in any of the 8 runs (about 49,000 requests).
- **No lost events:** the database had 1,772 orders after the runs and notifier's
  `orders_total` was also 1,772, so every order made it through Kafka.

Note that the 5% of users who check out really do buy things, so stock goes
down over a run. By the end, four products had sold out. Those checkouts get the
normal "not enough stock" answer, which the load test counts as a correct
response, not a failure. Reset the stock with `docker compose down -v` (this
wipes the data) or refill it on `/admin/products`.

## Known limitations

- **No payment.** Checkout just records the order.
- **Simple order rollback.** If one item is out of stock, orders gives back the
  stock it already took with negative decrements. This is not a real distributed
  transaction: if orders crashed in the middle, some stock could stay taken.
- **One MariaDB instance.** No replicas or backups; the pod restarts on the same
  disk.
- **One Kafka broker** with an emptyDir in Kubernetes. If the Kafka pod restarts,
  events that haven't been read yet are lost.
- **notifier is fixed at one replica,** so the websocket side doesn't scale out
  and goes down briefly during a redeploy.
- **Redis has no volume in Kubernetes.** A Redis restart resets the usage stats
  and the live order totals (the cache just refills).
- **Tokens can't be revoked.** A JWT is valid until it expires (1 hour).
- **Plain HTTP on GKE.** There's no TLS or domain name.

## Repo layout

```
docker-compose.yml  .env.example        local setup
db/init.sql                             databases and tables
common/auth_utils.py                    JWT helpers, login_required / admin_required
common/stats.py                         usage stats hooks and /admin/stats
auth/ catalog/ orders/ notifier/ web/   one Flask service each (app.py, Dockerfile, requirements.txt)
k8s/                                    Kubernetes YAML for GKE
scripts/                                build_push.sh, deploy.sh, smoke_test.sh, ws_check.py
loadtest/                               locustfile.py, run_matrix.sh, summarize.py, results/
```
