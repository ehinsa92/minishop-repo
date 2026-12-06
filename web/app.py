"""web: the MiniShop website (port 5000).

No database here. Every page talks to auth, catalog, orders and notifier
over REST. The JWT and the cart live in the Flask session cookie.
"""
import logging
import os
from functools import wraps

import redis
import requests
from flask import Flask, abort, flash, redirect, render_template, request, session, url_for

from common.auth_utils import decode_token
from common.stats import get_stats, init_stats, redis_from_env

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("web")

AUTH_URL = os.environ.get("AUTH_URL", "http://localhost:5001")
CATALOG_URL = os.environ.get("CATALOG_URL", "http://localhost:5002")
ORDERS_URL = os.environ.get("ORDERS_URL", "http://localhost:5003")
NOTIFIER_URL = os.environ.get("NOTIFIER_URL", "http://localhost:5004")
NOTIFIER_PUBLIC_URL = os.environ.get("NOTIFIER_PUBLIC_URL", "http://localhost:5004")
TIMEOUT = 3

app = Flask(__name__)
app.secret_key = os.environ["SECRET_KEY"]
r = redis_from_env()
init_stats(app, "web", r, add_route=False)


# ---- talking to the other services ----

def call(method, url, token=None, **kwargs):
    """requests.request with our timeout and the token. Returns None if the
    service could not be reached at all."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        return requests.request(method, url, headers=headers, timeout=TIMEOUT, **kwargs)
    except requests.RequestException as e:
        log.warning("%s %s failed: %s", method, url, e)
        return None


def catalog_get(path):
    resp = call("GET", CATALOG_URL + path)
    # remember HIT / MISS / BYPASS so the footer can show it
    if resp is not None:
        session["x_cache"] = resp.headers.get("X-Cache", "none")
    return resp


def error_text(resp, default="something went wrong"):
    if resp is None:
        return "service unavailable, please try again"
    try:
        return resp.json().get("error", default)
    except ValueError:
        return default


# ---- login state ----

def current_user():
    claims = decode_token(session.get("token"))
    if claims is None and "token" in session:
        # expired or broken token, treat as logged out
        session.pop("token")
    return claims


def login_page(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if current_user() is None:
            flash("Please log in first.")
            return redirect(url_for("login", next=request.path))
        return f(*args, **kwargs)
    return wrapper


def admin_page(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        user = current_user()
        if user is None:
            return redirect(url_for("login", next=request.path))
        if user.get("role") != "admin":
            abort(403)
        return f(*args, **kwargs)
    return wrapper


@app.context_processor
def template_globals():
    cart = session.get("cart", {})
    return {
        "user": current_user(),
        "cart_count": sum(cart.values()),
        "x_cache": session.get("x_cache"),
    }


def cart_lines():
    """Join the cart in the session with product data from catalog."""
    cart = session.get("cart", {})
    if not cart:
        return [], 0
    resp = catalog_get("/products")
    if resp is None or resp.status_code != 200:
        return None, 0
    products = {str(p["id"]): p for p in resp.json()}

    lines = []
    for pid, qty in cart.items():
        if pid in products:
            p = products[pid]
            lines.append({"product": p, "quantity": qty, "subtotal": p["price"] * qty})
    total = round(sum(l["subtotal"] for l in lines), 2)
    return lines, total


# ---- shop pages ----

@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/")
def index():
    resp = catalog_get("/products")
    if resp is None or resp.status_code != 200:
        flash("The catalog is unavailable right now.")
        products = []
    else:
        products = resp.json()
    return render_template("index.html", products=products)


@app.get("/product/<int:product_id>")
def product(product_id):
    resp = catalog_get(f"/products/{product_id}")
    if resp is not None and resp.status_code == 404:
        abort(404)
    if resp is None or resp.status_code != 200:
        flash("The catalog is unavailable right now.")
        return redirect(url_for("index"))
    return render_template("product.html", p=resp.json())


@app.route("/cart", methods=["GET", "POST"])
def cart():
    if request.method == "POST":
        cart = session.get("cart", {})
        pid = request.form.get("product_id", "")
        action = request.form.get("action", "add")
        try:
            qty = int(request.form.get("quantity", 1))
        except ValueError:
            qty = 1

        if not pid.isdigit():
            abort(400)
        if action == "add" and qty > 0:
            cart[pid] = cart.get(pid, 0) + qty
            flash("Added to cart.")
        elif action == "update" and qty > 0:
            cart[pid] = qty
        else:
            cart.pop(pid, None)

        session["cart"] = cart
        return redirect(safe_next(request.form.get("back") or url_for("cart")))

    lines, total = cart_lines()
    if lines is None:
        flash("The catalog is unavailable right now.")
        lines = []
    return render_template("cart.html", lines=lines, total=total)


@app.route("/checkout", methods=["GET", "POST"])
@login_page
def checkout():
    lines, total = cart_lines()
    if not lines:
        flash("Your cart is empty.")
        return redirect(url_for("cart"))

    if request.method == "GET":
        return render_template("checkout.html", lines=lines, total=total)

    items = [{"product_id": l["product"]["id"], "quantity": l["quantity"]} for l in lines]
    resp = call("POST", ORDERS_URL + "/orders", token=session["token"], json={"items": items})

    if resp is not None and resp.status_code == 201:
        session["cart"] = {}
        flash(f"Thanks! Order #{resp.json()['order_id']} was placed.")
        return redirect(url_for("orders"))

    flash("Could not place the order: " + error_text(resp))
    return redirect(url_for("cart"))


@app.get("/orders")
@login_page
def orders():
    resp = call("GET", ORDERS_URL + "/orders", token=session["token"])
    if resp is None or resp.status_code != 200:
        flash("Could not load orders: " + error_text(resp))
        return render_template("orders.html", orders=[])
    return render_template("orders.html", orders=resp.json())


# ---- accounts ----

def safe_next(target):
    # only allow redirects back into this site
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return url_for("index")


def do_login(email, password):
    resp = call("POST", AUTH_URL + "/login", json={"email": email, "password": password})
    if resp is not None and resp.status_code == 200:
        session["token"] = resp.json()["token"]
        return None
    return error_text(resp)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        error = do_login(request.form.get("email", ""), request.form.get("password", ""))
        if error is None:
            return redirect(safe_next(request.form.get("next")))
        flash(error)
    return render_template("login.html", next=request.args.get("next", ""))


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        email = request.form.get("email", "")
        password = request.form.get("password", "")
        resp = call("POST", AUTH_URL + "/register", json={"email": email, "password": password})
        if resp is not None and resp.status_code == 201:
            # log them straight in
            do_login(email, password)
            flash("Account created. Welcome!")
            return redirect(url_for("index"))
        flash(error_text(resp))
    return render_template("register.html")


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


# ---- admin pages ----

def product_form():
    """Read the add/edit product form into a dict for the catalog API."""
    return {
        "name": request.form.get("name", ""),
        "description": request.form.get("description", ""),
        "price": request.form.get("price", ""),
        "stock": request.form.get("stock", "0"),
        "image_url": request.form.get("image_url", ""),
    }


@app.route("/admin/products", methods=["GET", "POST"])
@admin_page
def admin_products():
    if request.method == "POST":
        resp = call("POST", CATALOG_URL + "/products", token=session["token"], json=product_form())
        if resp is not None and resp.status_code == 201:
            flash(f"Added {resp.json()['name']}.")
        else:
            flash("Could not add product: " + error_text(resp))
        return redirect(url_for("admin_products"))

    resp = catalog_get("/products")
    products = resp.json() if resp is not None and resp.status_code == 200 else []
    return render_template("admin_products.html", products=products)


@app.route("/admin/products/<int:product_id>/edit", methods=["GET", "POST"])
@admin_page
def admin_edit_product(product_id):
    if request.method == "POST":
        resp = call("PUT", f"{CATALOG_URL}/products/{product_id}",
                    token=session["token"], json=product_form())
        if resp is not None and resp.status_code == 200:
            flash("Product updated.")
            return redirect(url_for("admin_products"))
        flash("Could not update product: " + error_text(resp))

    resp = catalog_get(f"/products/{product_id}")
    if resp is None or resp.status_code != 200:
        abort(404)
    return render_template("admin_edit_product.html", p=resp.json())


@app.post("/admin/products/<int:product_id>/delete")
@admin_page
def admin_delete_product(product_id):
    resp = call("DELETE", f"{CATALOG_URL}/products/{product_id}", token=session["token"])
    if resp is not None and resp.status_code == 200:
        flash("Product deleted.")
    else:
        flash("Could not delete product: " + error_text(resp))
    return redirect(url_for("admin_products"))


@app.get("/admin/stats")
@admin_page
def admin_stats():
    services = [("auth", AUTH_URL), ("catalog", CATALOG_URL),
                ("orders", ORDERS_URL), ("notifier", NOTIFIER_URL)]
    tables = []
    for name, base in services:
        resp = call("GET", base + "/admin/stats", token=session["token"])
        if resp is not None and resp.status_code == 200:
            tables.append(resp.json())
        else:
            tables.append({"service": name, "endpoints": {}, "error": error_text(resp)})

    # web's own numbers come straight from Redis
    try:
        tables.append(get_stats(r, "web"))
    except redis.RedisError:
        tables.append({"service": "web", "endpoints": {}, "error": "redis is down"})

    return render_template("admin_stats.html", tables=tables)


@app.get("/admin/live")
@admin_page
def admin_live():
    resp = call("GET", NOTIFIER_URL + "/admin/summary", token=session["token"])
    if resp is not None and resp.status_code == 200:
        summary = resp.json()
    else:
        summary = {"orders_total": 0, "revenue": 0}
        flash("Could not load the summary from the notifier.")
    return render_template("admin_live.html", summary=summary,
                           token=session["token"], notifier_url=NOTIFIER_PUBLIC_URL)


@app.errorhandler(403)
def forbidden(e):
    return render_template("error.html", message="Admins only, sorry."), 403


@app.errorhandler(404)
def not_found(e):
    return render_template("error.html", message="Page not found."), 404
