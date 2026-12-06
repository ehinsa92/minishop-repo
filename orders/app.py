"""orders service: checkout and order history (port 5003).

Placing an order:
  1. look up each product in catalog (name and price)
  2. ask catalog to decrement the stock for each item
     (if one fails, give back the stock we already took and return 409)
  3. save the order in orders_db
  4. publish an order_created event to Kafka for the notifier
"""
import json
import logging
import os
from datetime import datetime, timezone

import pymysql
import requests
from flask import Flask, g, jsonify, request
from kafka import KafkaProducer

from common.auth_utils import login_required
from common.stats import init_stats, redis_from_env

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("orders")
# kafka-python logs every connection at INFO, which drowns out our own lines
logging.getLogger("kafka").setLevel(logging.WARNING)

CATALOG_URL = os.environ.get("CATALOG_URL", "http://localhost:5002")
INTERNAL_KEY = os.environ.get("INTERNAL_KEY", "")
KAFKA_BOOTSTRAP = os.environ.get("KAFKA_BOOTSTRAP", "kafka:9092")
KAFKA_TOPIC = os.environ.get("KAFKA_TOPIC", "orders")
TIMEOUT = 3

app = Flask(__name__)
r = redis_from_env()
init_stats(app, "orders", r)

_producer = None


def get_db():
    return pymysql.connect(
        host=os.environ["DB_HOST"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        database="orders_db",
        cursorclass=pymysql.cursors.DictCursor,
    )


def get_producer():
    # Created on first use, not at startup, so orders still boots
    # (and takes orders) even if Kafka is down.
    global _producer
    if _producer is None:
        _producer = KafkaProducer(
            bootstrap_servers=KAFKA_BOOTSTRAP,
            value_serializer=lambda v: json.dumps(v).encode("utf-8"),
            max_block_ms=2000,
        )
    return _producer


def publish_order(event):
    try:
        get_producer().send(KAFKA_TOPIC, event).get(timeout=2)
        log.info("published order %s to kafka topic %s", event["order_id"], KAFKA_TOPIC)
    except Exception as e:
        # the order is already saved, so just log it and move on
        log.warning("could not publish order %s to kafka: %s", event["order_id"], e)


def change_stock(product_id, quantity):
    """Returns True if catalog accepted the change."""
    try:
        resp = requests.post(
            f"{CATALOG_URL}/internal/products/{product_id}/decrement",
            json={"quantity": quantity},
            headers={"X-Internal-Key": INTERNAL_KEY},
            timeout=TIMEOUT,
        )
        return resp.status_code == 200
    except requests.RequestException as e:
        log.warning("decrement call failed: %s", e)
        return False


def give_back(taken):
    for product_id, qty in taken:
        if not change_stock(product_id, -qty):
            log.error("could not restore %d of product %d", qty, product_id)


@app.get("/health")
def health():
    return jsonify(status="ok")


@app.post("/orders")
@login_required
def create_order():
    data = request.get_json(silent=True) or {}
    items = data.get("items")
    if not isinstance(items, list) or not items:
        return jsonify(error="items must be a non-empty list"), 400

    # check the input and look up each product's current name and price
    lines = []
    for item in items:
        try:
            product_id = int(item["product_id"])
            qty = int(item["quantity"])
        except (KeyError, TypeError, ValueError):
            return jsonify(error="each item needs a product_id and a quantity"), 400
        if qty < 1:
            return jsonify(error="quantity must be at least 1"), 400

        try:
            resp = requests.get(f"{CATALOG_URL}/products/{product_id}", timeout=TIMEOUT)
        except requests.RequestException:
            return jsonify(error="catalog is unavailable"), 503
        if resp.status_code == 404:
            return jsonify(error=f"product {product_id} not found"), 404
        if resp.status_code != 200:
            return jsonify(error="catalog is unavailable"), 503

        product = resp.json()
        lines.append({
            "product_id": product_id,
            "name": product["name"],
            "price": product["price"],
            "quantity": qty,
        })

    # take the stock, one item at a time
    taken = []
    for line in lines:
        if not change_stock(line["product_id"], line["quantity"]):
            give_back(taken)
            return jsonify(error=f"not enough stock for {line['name']}"), 409
        taken.append((line["product_id"], line["quantity"]))

    total = round(sum(line["price"] * line["quantity"] for line in lines), 2)
    # stored as plain UTC (the DATETIME column has no time zone)
    created_at = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    user_id = int(g.user["sub"])
    email = g.user["email"]

    # save the order and its items in one transaction
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO orders (user_id, user_email, total, created_at) "
                    "VALUES (%s, %s, %s, %s)",
                    (user_id, email, total, created_at),
                )
                order_id = cur.lastrowid
                cur.executemany(
                    "INSERT INTO order_items (order_id, product_id, product_name, unit_price, quantity) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    [(order_id, l["product_id"], l["name"], l["price"], l["quantity"]) for l in lines],
                )
            conn.commit()
    except pymysql.MySQLError as e:
        log.error("could not save order: %s", e)
        give_back(taken)
        return jsonify(error="could not save the order"), 500

    log.info("order %s created by %s, %d item(s), total %.2f",
             order_id, email, len(lines), total)

    order = {
        "order_id": order_id,
        "user_email": email,
        "total": total,
        "items": lines,
        "created_at": created_at.isoformat(),
    }
    publish_order({"event": "order_created", **order})
    return jsonify(order), 201


@app.get("/orders")
@login_required
def list_orders():
    is_admin = g.user.get("role") == "admin"

    with get_db() as conn, conn.cursor() as cur:
        if is_admin:
            cur.execute("SELECT * FROM orders ORDER BY id DESC")
        else:
            cur.execute("SELECT * FROM orders WHERE user_id = %s ORDER BY id DESC",
                        (int(g.user["sub"]),))
        orders = cur.fetchall()

        items_by_order = {}
        if orders:
            ids = [o["id"] for o in orders]
            marks = ", ".join(["%s"] * len(ids))
            cur.execute(f"SELECT * FROM order_items WHERE order_id IN ({marks})", ids)
            for it in cur.fetchall():
                items_by_order.setdefault(it["order_id"], []).append({
                    "product_id": it["product_id"],
                    "name": it["product_name"],
                    "price": float(it["unit_price"]),
                    "quantity": it["quantity"],
                })

    result = []
    for o in orders:
        result.append({
            "order_id": o["id"],
            "user_email": o["user_email"],
            "total": float(o["total"]),
            "created_at": o["created_at"].isoformat(),
            "items": items_by_order.get(o["id"], []),
        })
    return jsonify(result)
