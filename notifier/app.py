"""notifier service: Kafka consumer + websocket push to admins (port 5004).

A background thread reads order_created events from the Kafka "orders"
topic. For each one it bumps the running totals in Redis and pushes the
event over Socket.IO to every admin who has /admin/live open.

This service must run as exactly one process (gunicorn -w 1, one replica),
because the Socket.IO sessions live in memory.
"""
import json
import logging
import os
import time

import redis
from flask import Flask, jsonify
from flask_socketio import SocketIO, join_room
from kafka import KafkaConsumer
from kafka.admin import KafkaAdminClient, NewTopic
from kafka.errors import TopicAlreadyExistsError

from common.auth_utils import admin_required, decode_token
from common.stats import init_stats, redis_from_env

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("notifier")
# kafka-python logs every connection at INFO, which drowns out our own lines
logging.getLogger("kafka").setLevel(logging.WARNING)

KAFKA_BOOTSTRAP = os.environ.get("KAFKA_BOOTSTRAP", "kafka:9092")
KAFKA_TOPIC = os.environ.get("KAFKA_TOPIC", "orders")
SUMMARY_KEY = "shop:summary"

app = Flask(__name__)
r = redis_from_env()
init_stats(app, "notifier", r)
socketio = SocketIO(app, async_mode="threading", cors_allowed_origins="*")


# ---- websocket side ----

@socketio.on("connect")
def on_connect(auth):
    # the browser sends {token: "<jwt>"} when it connects
    token = auth.get("token") if isinstance(auth, dict) else None
    claims = decode_token(token)
    if claims is None or claims.get("role") != "admin":
        log.info("rejected websocket connection (not an admin)")
        return False
    join_room("admins")
    log.info("admin %s connected", claims["email"])


# ---- kafka side ----

def make_topic():
    """Create the topic up front. If the consumer subscribes before the topic
    exists it can take minutes to notice it, and we would miss the first orders."""
    admin = KafkaAdminClient(bootstrap_servers=KAFKA_BOOTSTRAP)
    try:
        admin.create_topics([NewTopic(KAFKA_TOPIC, num_partitions=1, replication_factor=1)])
        log.info("created topic %s", KAFKA_TOPIC)
    except TopicAlreadyExistsError:
        pass
    finally:
        admin.close()


def handle_event(event):
    if event.get("event") != "order_created":
        return
    try:
        pipe = r.pipeline()
        pipe.hincrby(SUMMARY_KEY, "orders_total", 1)
        pipe.hincrbyfloat(SUMMARY_KEY, "revenue", float(event.get("total", 0)))
        pipe.execute()
    except redis.RedisError as e:
        log.warning("could not update summary: %s", e)
    socketio.emit("order_created", event, to="admins")
    log.info("pushed order %s to admins", event.get("order_id"))


def consume_orders():
    # Loop forever. If Kafka isn't up yet (or goes away), wait and try again.
    while True:
        try:
            make_topic()
            consumer = KafkaConsumer(
                KAFKA_TOPIC,
                bootstrap_servers=KAFKA_BOOTSTRAP,
                group_id="notifier",
                auto_offset_reset="latest",
                value_deserializer=lambda b: json.loads(b.decode("utf-8")),
            )
            log.info("listening on kafka topic %s", KAFKA_TOPIC)
            for message in consumer:
                try:
                    handle_event(message.value)
                except Exception:
                    log.exception("bad event: %r", message.value)
        except Exception as e:
            log.warning("kafka problem (%s), retrying in 5 seconds", e)
            time.sleep(5)


# ---- REST ----

@app.get("/health")
def health():
    return jsonify(status="ok")


@app.get("/admin/summary")
@admin_required
def summary():
    try:
        data = r.hgetall(SUMMARY_KEY)
    except redis.RedisError:
        return jsonify(error="summary unavailable, redis is down"), 503
    return jsonify(
        orders_total=int(data.get("orders_total", 0)),
        revenue=round(float(data.get("revenue", 0)), 2),
    )


socketio.start_background_task(consume_orders)
