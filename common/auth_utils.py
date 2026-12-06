"""JWT helpers shared by every service.

Tokens are created by the auth service but every service can check them on
its own, because they all get the same JWT_SECRET. That way catalog and
orders never need to call auth on each request.
"""
import os
from datetime import datetime, timedelta, timezone
from functools import wraps

import jwt
from flask import g, jsonify, request

TOKEN_HOURS = 1


def _secret():
    return os.environ["JWT_SECRET"]


def make_token(user_id, email, role):
    now = datetime.now(timezone.utc)
    claims = {
        # PyJWT wants "sub" to be a string
        "sub": str(user_id),
        "email": email,
        "role": role,
        "iat": now,
        "exp": now + timedelta(hours=TOKEN_HOURS),
    }
    return jwt.encode(claims, _secret(), algorithm="HS256")


def decode_token(token):
    """Return the claims dict, or None if the token is missing, bad or expired."""
    if not token:
        return None
    try:
        return jwt.decode(token, _secret(), algorithms=["HS256"])
    except jwt.InvalidTokenError:
        return None


def _bearer_claims():
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    return decode_token(header[len("Bearer "):])


def login_required(f):
    """401 unless the request has a valid Bearer token. Claims go in g.user."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        claims = _bearer_claims()
        if claims is None:
            return jsonify(error="missing or invalid token"), 401
        g.user = claims
        return f(*args, **kwargs)
    return wrapper


def admin_required(f):
    """Like login_required, but also 403 if the role is not admin."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        claims = _bearer_claims()
        if claims is None:
            return jsonify(error="missing or invalid token"), 401
        if claims.get("role") != "admin":
            return jsonify(error="admin only"), 403
        g.user = claims
        return f(*args, **kwargs)
    return wrapper
