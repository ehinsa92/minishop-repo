"""Per-endpoint usage stats kept in Redis.

Each service calls init_stats(app, "catalog", r). After that every request
(except /health) updates three Redis hashes:

    stats:<service>:count    endpoint -> number of requests
    stats:<service>:ms       endpoint -> total milliseconds spent
    stats:<service>:errors   endpoint -> number of 4xx/5xx responses

The endpoint key is the method plus the Flask URL rule, for example
"GET /products/<int:product_id>", so /products/1 and /products/2 count as
the same endpoint.
"""
import logging
import os
import time

import redis
from flask import g, jsonify, request
from redis.backoff import NoBackoff
from redis.retry import Retry

from common.auth_utils import admin_required

log = logging.getLogger(__name__)

# If Redis fails, skip it for a few seconds instead of waiting on it again
# for every request. Each process keeps its own copy of this.
SKIP_SECONDS = 10
_skip_until = 0


def redis_down():
    return time.time() < _skip_until


def mark_redis_down():
    global _skip_until
    _skip_until = time.time() + SKIP_SECONDS


def redis_from_env():
    # short timeouts and no automatic retries, so a dead Redis costs one
    # quick failure instead of hanging the request
    return redis.Redis(
        host=os.environ.get("REDIS_HOST", "localhost"),
        port=int(os.environ.get("REDIS_PORT", "6379")),
        decode_responses=True,
        socket_timeout=1,
        socket_connect_timeout=1,
        retry=Retry(NoBackoff(), 0),
    )


def get_stats(r, service):
    """Read the three hashes back and turn them into {endpoint: {...}}."""
    counts = r.hgetall(f"stats:{service}:count")
    total_ms = r.hgetall(f"stats:{service}:ms")
    errors = r.hgetall(f"stats:{service}:errors")

    endpoints = {}
    for endpoint in sorted(counts):
        n = int(counts[endpoint])
        endpoints[endpoint] = {
            "count": n,
            "avg_ms": round(float(total_ms.get(endpoint, 0)) / n, 2) if n else 0,
            "errors": int(errors.get(endpoint, 0)),
        }
    return {"service": service, "endpoints": endpoints}


def init_stats(app, service, r, add_route=True):
    @app.before_request
    def start_timer():
        g.start_time = time.perf_counter()

    @app.after_request
    def record(response):
        if request.path == "/health" or "start_time" not in g or redis_down():
            return response

        ms = (time.perf_counter() - g.start_time) * 1000
        rule = request.url_rule.rule if request.url_rule else "<no match>"
        endpoint = f"{request.method} {rule}"

        try:
            pipe = r.pipeline()
            pipe.hincrby(f"stats:{service}:count", endpoint, 1)
            pipe.hincrbyfloat(f"stats:{service}:ms", endpoint, ms)
            if response.status_code >= 400:
                pipe.hincrby(f"stats:{service}:errors", endpoint, 1)
            pipe.execute()
        except redis.RedisError as e:
            # stats are nice to have, never worth failing a request over
            log.warning("could not record stats: %s", e)
            mark_redis_down()
        return response

    # web shows stats on an HTML page instead, so it passes add_route=False
    if add_route:
        @app.get("/admin/stats")
        @admin_required
        def admin_stats():
            try:
                return jsonify(get_stats(r, service))
            except redis.RedisError:
                return jsonify(error="stats unavailable, redis is down"), 503
