"""catalog service: products, stock and the Redis cache (port 5002)."""
import json
import logging
import os
import time

import pymysql
import redis
from flask import Flask, Response, jsonify, request

from common.auth_utils import admin_required
from common.stats import init_stats, mark_redis_down, redis_down, redis_from_env

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("catalog")

CACHE_ENABLED = os.environ.get("CACHE_ENABLED", "true").lower() != "false"
CACHE_TTL = int(os.environ.get("CACHE_TTL", "60"))
INTERNAL_KEY = os.environ.get("INTERNAL_KEY", "")

app = Flask(__name__)
r = redis_from_env()
init_stats(app, "catalog", r)

FIELDS = "id, name, description, price, stock, image_url"


def placeholder(text):
    return "https://placehold.co/400x300?text=" + text.replace(" ", "+")


SEED_PRODUCTS = [
    ("Ceramic Coffee Mug", "12 oz stoneware mug, dishwasher safe.", 12.99, 240),
    ("Insulated Water Bottle", "Keeps drinks cold for 24 hours. 20 oz.", 24.50, 180),
    ("Canvas Tote Bag", "Heavy cotton tote with an inside pocket.", 15.00, 300),
    ("Spiral Notebook", "A5, 120 dotted pages.", 6.75, 400),
    ("Gel Pen Set", "Ten pens, assorted colors, 0.7 mm.", 9.99, 350),
    ("LED Desk Lamp", "Three brightness levels and a USB port.", 34.00, 120),
    ("Wireless Mouse", "Quiet clicks, runs on one AA battery.", 19.95, 200),
    ("USB-C Cable", "2 m braided cable, supports fast charging.", 11.49, 500),
    ("Laptop Sleeve", "Padded sleeve for 13 to 14 inch laptops.", 27.00, 150),
    ("Bluetooth Speaker", "Small, loud enough, about 10 hours of battery.", 45.00, 100),
    ("Soy Candle", "Cedar and vanilla, burns about 40 hours.", 16.00, 220),
    ("Pothos Plant", "Easy houseplant in a 4 inch pot.", 13.50, 90),
]


def get_db():
    return pymysql.connect(
        host=os.environ["DB_HOST"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        database="catalog_db",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


def seed_products():
    """Insert the sample products if the table is empty."""
    for attempt in range(10):
        try:
            with get_db() as conn, conn.cursor() as cur:
                # Several gunicorn workers (and pods) start at the same time.
                # GET_LOCK makes them take turns so we only seed once.
                cur.execute("SELECT GET_LOCK('catalog_seed', 10)")
                cur.execute("SELECT COUNT(*) AS n FROM products")
                if cur.fetchone()["n"] == 0:
                    log.info("seeding %d products", len(SEED_PRODUCTS))
                    cur.executemany(
                        "INSERT INTO products (name, description, price, stock, image_url) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        [(n, d, p, s, placeholder(n)) for n, d, p, s in SEED_PRODUCTS],
                    )
                cur.execute("SELECT RELEASE_LOCK('catalog_seed')")
            return
        except pymysql.MySQLError as e:
            log.warning("db not ready (%s), retrying", e)
            time.sleep(2)
    raise RuntimeError("could not reach the database")


def to_dict(row):
    # DECIMAL comes back as Decimal, which json.dumps can't handle
    row["price"] = float(row["price"])
    return row


# ---- cache helpers ----
# All of these swallow Redis errors so the catalog keeps working
# (just slower) if Redis goes away.

def cache_get(key):
    if redis_down():
        return None
    try:
        return r.get(key)
    except redis.RedisError as e:
        log.warning("cache get failed: %s", e)
        mark_redis_down()
        return None


def cache_set(key, value):
    if redis_down():
        return
    try:
        r.setex(key, CACHE_TTL, value)
    except redis.RedisError as e:
        log.warning("cache set failed: %s", e)
        mark_redis_down()


def cache_clear(product_id=None):
    # If this gets skipped, the old value can live on for at most CACHE_TTL
    # seconds. Stock itself is always checked in MariaDB, so orders are safe.
    if not CACHE_ENABLED or redis_down():
        return
    keys = ["products:all"]
    if product_id is not None:
        keys.append(f"product:{product_id}")
    try:
        r.delete(*keys)
    except redis.RedisError as e:
        log.warning("cache delete failed: %s", e)
        mark_redis_down()


def json_response(body, status=200, x_cache=None):
    resp = Response(body, status=status, mimetype="application/json")
    if x_cache:
        resp.headers["X-Cache"] = x_cache
    return resp


def serve_cached(key, load):
    """Cache-aside: try Redis, else call load() and store the result.

    load() returns the data to send, or None for "not found".
    """
    if not CACHE_ENABLED:
        data = load()
        if data is None:
            return jsonify(error="product not found"), 404
        return json_response(json.dumps(data), x_cache="BYPASS")

    cached = cache_get(key)
    if cached is not None:
        return json_response(cached, x_cache="HIT")

    data = load()
    if data is None:
        return jsonify(error="product not found"), 404
    body = json.dumps(data)
    cache_set(key, body)
    return json_response(body, x_cache="MISS")


def load_all():
    with get_db() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {FIELDS} FROM products ORDER BY id")
        return [to_dict(row) for row in cur.fetchall()]


def load_one(product_id):
    with get_db() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {FIELDS} FROM products WHERE id = %s", (product_id,))
        row = cur.fetchone()
    return to_dict(row) if row else None


def read_product_fields(data, partial):
    """Pull the product fields out of a JSON body.

    Returns (fields, error). With partial=True (PUT) missing fields are fine.
    """
    fields = {}
    if "name" in data:
        fields["name"] = str(data["name"]).strip()
    if "description" in data:
        fields["description"] = str(data["description"])
    if "image_url" in data:
        fields["image_url"] = str(data["image_url"])
    try:
        if "price" in data:
            fields["price"] = round(float(data["price"]), 2)
        if "stock" in data:
            fields["stock"] = int(data["stock"])
    except (TypeError, ValueError):
        return None, "price must be a number and stock an integer"

    if not partial and (not fields.get("name") or "price" not in fields):
        return None, "name and price are required"
    if fields.get("price", 0) < 0 or fields.get("stock", 0) < 0:
        return None, "price and stock can't be negative"
    if "name" in fields and not fields["name"]:
        return None, "name can't be empty"
    return fields, None


# ---- routes ----

@app.get("/health")
def health():
    return jsonify(status="ok")


@app.get("/products")
def list_products():
    return serve_cached("products:all", load_all)


@app.get("/products/<int:product_id>")
def get_product(product_id):
    return serve_cached(f"product:{product_id}", lambda: load_one(product_id))


@app.post("/products")
@admin_required
def create_product():
    fields, error = read_product_fields(request.get_json(silent=True) or {}, partial=False)
    if error:
        return jsonify(error=error), 400

    fields.setdefault("description", "")
    fields.setdefault("stock", 0)
    if not fields.get("image_url"):
        fields["image_url"] = placeholder(fields["name"])

    with get_db() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO products (name, description, price, stock, image_url) "
            "VALUES (%(name)s, %(description)s, %(price)s, %(stock)s, %(image_url)s)",
            fields,
        )
        new_id = cur.lastrowid

    cache_clear(new_id)
    return jsonify(load_one(new_id)), 201


@app.put("/products/<int:product_id>")
@admin_required
def update_product(product_id):
    fields, error = read_product_fields(request.get_json(silent=True) or {}, partial=True)
    if error:
        return jsonify(error=error), 400
    if load_one(product_id) is None:
        return jsonify(error="product not found"), 404

    if fields:
        # column names come from our own list above, never from the user
        sets = ", ".join(f"{col} = %s" for col in fields)
        with get_db() as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE products SET {sets} WHERE id = %s",
                        (*fields.values(), product_id))

    cache_clear(product_id)
    return jsonify(load_one(product_id))


@app.delete("/products/<int:product_id>")
@admin_required
def delete_product(product_id):
    with get_db() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM products WHERE id = %s", (product_id,))
        deleted = cur.rowcount

    if not deleted:
        return jsonify(error="product not found"), 404
    cache_clear(product_id)
    return jsonify(deleted=product_id)


@app.post("/internal/products/<int:product_id>/decrement")
def decrement_stock(product_id):
    """Called by the orders service only. Takes stock away (or gives it back
    if quantity is negative) in one atomic UPDATE, so two orders can't both
    buy the last item."""
    if not INTERNAL_KEY or request.headers.get("X-Internal-Key") != INTERNAL_KEY:
        return jsonify(error="bad internal key"), 401

    data = request.get_json(silent=True) or {}
    try:
        qty = int(data.get("quantity"))
    except (TypeError, ValueError):
        return jsonify(error="quantity must be an integer"), 400
    if qty == 0:
        return jsonify(error="quantity can't be 0"), 400

    # For a negative qty, "stock >= qty" is always true, so restoring works too.
    with get_db() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE products SET stock = stock - %s WHERE id = %s AND stock >= %s",
            (qty, product_id, qty),
        )
        changed = cur.rowcount

    if changed == 0:
        return jsonify(error="not enough stock (or no such product)"), 409

    cache_clear(product_id)
    return jsonify(product_id=product_id, decremented=qty)


seed_products()
