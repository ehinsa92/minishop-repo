"""auth service: users, passwords and JWT tokens (port 5001)."""
import logging
import os
import time

import pymysql
from flask import Flask, g, jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

from common.auth_utils import admin_required, login_required, make_token
from common.stats import init_stats, redis_from_env

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("auth")

app = Flask(__name__)
r = redis_from_env()
init_stats(app, "auth", r)


def get_db():
    return pymysql.connect(
        host=os.environ["DB_HOST"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        database="auth_db",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


def create_admin():
    """Make sure the admin account from the env vars exists."""
    email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
    password = os.environ.get("ADMIN_PASSWORD", "")
    if not email or not password:
        log.warning("ADMIN_EMAIL / ADMIN_PASSWORD not set, no admin user created")
        return

    # the database might still be starting, so try a few times
    for attempt in range(10):
        try:
            with get_db() as conn, conn.cursor() as cur:
                # INSERT IGNORE: do nothing if the email already exists
                cur.execute(
                    "INSERT IGNORE INTO users (email, password_hash, role) "
                    "VALUES (%s, %s, 'admin')",
                    (email, generate_password_hash(password)),
                )
            return
        except pymysql.MySQLError as e:
            log.warning("db not ready (%s), retrying", e)
            time.sleep(2)
    raise RuntimeError("could not reach the database")


@app.get("/health")
def health():
    return jsonify(status="ok")


@app.post("/register")
def register():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))

    if "@" not in email or len(password) < 6:
        return jsonify(error="need a valid email and a password of at least 6 characters"), 400

    try:
        with get_db() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (email, password_hash) VALUES (%s, %s)",
                (email, generate_password_hash(password)),
            )
            user_id = cur.lastrowid
    except pymysql.IntegrityError:
        return jsonify(error="email already registered"), 409

    return jsonify(id=user_id, email=email, role="customer"), 201


@app.post("/login")
def login():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))

    with get_db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM users WHERE email = %s", (email,))
        user = cur.fetchone()

    if user is None or not check_password_hash(user["password_hash"], password):
        return jsonify(error="wrong email or password"), 401

    return jsonify(token=make_token(user["id"], user["email"], user["role"]))


@app.get("/me")
@login_required
def me():
    return jsonify(id=int(g.user["sub"]), email=g.user["email"], role=g.user["role"])


@app.get("/admin/users")
@admin_required
def list_users():
    with get_db() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, email, role, created_at FROM users ORDER BY id")
        users = cur.fetchall()
    for u in users:
        u["created_at"] = u["created_at"].isoformat()
    return jsonify(users)


create_admin()
