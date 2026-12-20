import functools
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timedelta

from flask import (
    Flask,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND_ROOT = os.path.join(PROJECT_ROOT, "frontend")
LEGACY_DATABASE = os.path.join(PROJECT_ROOT, "instance", "campusbite.sqlite3")
IS_VERCEL = os.environ.get("VERCEL") == "1"
ADMIN_REGISTRATION_ID = os.environ.get("ADMIN_REGISTRATION_ID", "").strip()
SECRET_KEY = os.environ.get("SECRET_KEY")
if IS_VERCEL and not SECRET_KEY:
    raise RuntimeError("Set SECRET_KEY in the deployment environment.")
if IS_VERCEL and not re.fullmatch(r"[0-9]{8}", ADMIN_REGISTRATION_ID):
    raise RuntimeError("Set ADMIN_REGISTRATION_ID to the 8-digit admin account ID.")

DEFAULT_DATA_PATH = (
    "/tmp/campusbite.json" if IS_VERCEL
    else os.path.join(PROJECT_ROOT, "instance", "campusbite.json")
)

app = Flask(
    __name__,
    template_folder=os.path.join(FRONTEND_ROOT, "templates"),
    static_folder=os.path.join(FRONTEND_ROOT, "static"),
    instance_path=os.path.join(PROJECT_ROOT, "instance"),
)
app.config.update(
    SECRET_KEY=SECRET_KEY or secrets.token_hex(32),
    JSON_DATA_PATH=os.path.abspath(os.environ.get("JSON_DATA_PATH", DEFAULT_DATA_PATH)),
    ADMIN_REGISTRATION_ID=ADMIN_REGISTRATION_ID,
    ADMIN_SNAPSHOT_PATH=os.path.join(os.path.dirname(__file__), "dashboard_output.json"),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_VERCEL,
)

PICKUP_LOCATIONS = {
    f"Building {building} - Ground Floor" for building in range(25, 39)
}
STORE_LOCK = threading.RLock()
STORE_LISTS = ("users", "login_attempts", "login_events", "carts", "orders")
NEXT_ID_KEYS = {
    "users": "users",
    "login_attempts": "login_attempts",
    "login_events": "login_events",
    "carts": "carts",
    "orders": "orders",
}


def empty_store():
    return {
        "version": 1,
        "next_ids": {key: 1 for key in NEXT_ID_KEYS},
        "users": [],
        "login_attempts": [],
        "login_events": [],
        "carts": [],
        "orders": [],
    }


def atomic_write_json(path, payload):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=directory,
            prefix=".campusbite.",
            suffix=".tmp",
            delete=False,
        ) as output:
            temporary_path = output.name
            json.dump(payload, output, ensure_ascii=False, indent=2, allow_nan=False)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path and os.path.exists(temporary_path):
            os.unlink(temporary_path)


def table_exists(db, table_name):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone() is not None


def migrate_legacy_sqlite(path):
    store = empty_store()
    if not os.path.isfile(path):
        return store

    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        if not table_exists(db, "users"):
            return store

        for table in STORE_LISTS:
            if table_exists(db, table):
                store[table] = [
                    dict(row) for row in db.execute(f"SELECT * FROM {table}")
                ]

        cart_columns = (
            {row["name"] for row in db.execute("PRAGMA table_info(carts)")}
            if table_exists(db, "carts")
            else set()
        )
        carts_by_id = {cart["id"]: cart for cart in store["carts"]}
        for cart in store["carts"]:
            cart["items"] = []
            if "pickup_location" not in cart_columns:
                cart["pickup_location"] = ""

        if table_exists(db, "cart_items"):
            for row in db.execute("SELECT * FROM cart_items ORDER BY id"):
                cart = carts_by_id.get(row["cart_id"])
                if cart is not None:
                    cart["items"].append({
                        "name": row["name"],
                        "category": row["category"],
                        "base_price": row["base_price"],
                        "portion": row["portion"],
                        "quantity": row["quantity"],
                    })

        orders_by_id = {order["id"]: order for order in store["orders"]}
        for order in store["orders"]:
            order["items"] = []
        if table_exists(db, "order_items"):
            for row in db.execute("SELECT * FROM order_items ORDER BY id"):
                order = orders_by_id.get(row["order_id"])
                if order is not None:
                    order["items"].append({
                        "name": row["name"],
                        "category": row["category"],
                        "base_price": row["base_price"],
                        "portion": row["portion"],
                        "quantity": row["quantity"],
                    })

    for collection, key in NEXT_ID_KEYS.items():
        store["next_ids"][key] = max(
            (int(row["id"]) for row in store[collection]), default=0
        ) + 1
    return store


def validate_store(store):
    if not isinstance(store, dict) or store.get("version") != 1:
        raise ValueError("JSON store has an unsupported or invalid version.")
    if not isinstance(store.get("next_ids"), dict):
        raise ValueError("JSON store is missing its next_ids object.")
    for collection in STORE_LISTS:
        if not isinstance(store.get(collection), list):
            raise ValueError(f"JSON store field {collection!r} must be a list.")
    for key in NEXT_ID_KEYS:
        if not isinstance(store["next_ids"].get(key), int):
            raise ValueError(f"JSON store next_ids.{key} must be an integer.")
    return store


def initialize_store():
    path = app.config["JSON_DATA_PATH"]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with STORE_LOCK:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as source:
                validate_store(json.load(source))
            return
        store = migrate_legacy_sqlite(LEGACY_DATABASE)
        atomic_write_json(path, store)


def read_store():
    with STORE_LOCK:
        with open(app.config["JSON_DATA_PATH"], encoding="utf-8") as source:
            return validate_store(json.load(source))


def update_store(update):
    with STORE_LOCK:
        with open(app.config["JSON_DATA_PATH"], encoding="utf-8") as source:
            store = validate_store(json.load(source))
        result = update(store)
        atomic_write_json(app.config["JSON_DATA_PATH"], store)
        return result


def next_id(store, collection):
    key = NEXT_ID_KEYS[collection]
    value = store["next_ids"][key]
    store["next_ids"][key] += 1
    return value


def get_user_by_id(store, user_id):
    return next(
        (user for user in store["users"] if user["id"] == user_id),
        None,
    )


def get_current_user():
    user = get_user_by_id(read_store(), session.get("user_id"))
    if user is None:
        session.clear()
        return None
    return user


def format_local_timestamp(timestamp):
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")


def csrf_token():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_urlsafe(32)
    return session["_csrf_token"]


def require_csrf_token():
    token = session.get("_csrf_token", "")
    submitted = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
    if not token or not hmac.compare_digest(token, submitted):
        abort(400, description="The form expired. Reload the page and try again.")


def render_auth(mode, error=None, registration_id=""):
    captcha_question = None
    if mode == "login":
        left, right = secrets.randbelow(9) + 1, secrets.randbelow(9) + 1
        session["captcha_answer"] = str(left + right)
        captcha_question = f"{left} + {right}"
    return render_template(
        "auth.html",
        mode=mode,
        error=error,
        registration_id=registration_id,
        csrf_token=csrf_token(),
        captcha_question=captcha_question,
    )


def login_required(view):
    @functools.wraps(view)
    def wrapped_view(**kwargs):
        user = get_current_user()
        if user is None:
            return redirect(url_for("login"))
        g.registration_id = user["registration_id"]
        return view(**kwargs)

    return wrapped_view


def is_admin(registration_id):
    admin_id = app.config["ADMIN_REGISTRATION_ID"]
    return bool(
        re.fullmatch(r"[0-9]{8}", admin_id)
        and hmac.compare_digest(registration_id, admin_id)
    )


def login_is_rate_limited(store, registration_id, remote_addr, now):
    cutoff = now - 600
    return sum(
        1 for attempt in store["login_attempts"]
        if attempt["registration_id"] == registration_id
        and attempt["remote_addr"] == remote_addr
        and attempt["attempted_at"] > cutoff
    ) >= 5


def record_failed_login(store, registration_id, remote_addr, now):
    store["login_attempts"] = [
        attempt for attempt in store["login_attempts"]
        if attempt["attempted_at"] >= now - 86400
    ]
    store["login_attempts"].append({
        "id": next_id(store, "login_attempts"),
        "registration_id": registration_id,
        "remote_addr": remote_addr,
        "attempted_at": now,
    })


def parse_cart_items(payload):
    if not isinstance(payload, list) or len(payload) > 100:
        raise ValueError("Cart can contain at most 100 item rows.")
    items_by_key = {}
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("Cart item has an invalid format.")
        name = item.get("name")
        category = item.get("category")
        portion = item.get("portion")
        price = item.get("price")
        quantity = item.get("quantity")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
            raise ValueError("Each item needs a valid name.")
        if category not in ("meals", "snacks", "beverages"):
            raise ValueError("Each item needs a valid category.")
        if portion not in ("full", "half"):
            raise ValueError("Each item needs a valid portion.")
        if isinstance(price, bool) or not isinstance(price, (int, float)):
            raise ValueError("Each item needs a valid price.")
        if price <= 0 or price > 100000 or not math.isfinite(price):
            raise ValueError("Item price must be greater than ₹0 and at most ₹100,000.")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 99:
            raise ValueError("Item quantity must be between 1 and 99.")
        key = (name.strip(), portion)
        if key in items_by_key:
            raise ValueError("Cart contains a duplicate item row.")
        items_by_key[key] = {
            "name": name.strip(),
            "category": category,
            "base_price": round(float(price), 2),
            "portion": portion,
            "quantity": quantity,
        }
    return list(items_by_key.values())


def item_unit_price(item):
    return item["base_price"] / 2 if item["portion"] == "half" else item["base_price"]


def item_total(item):
    return item_unit_price(item) * item["quantity"]


def authenticated_json_body():
    if not request.is_json:
        return None, (jsonify(error="Send the request as JSON."), 415)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return None, (jsonify(error="Request body must be a JSON object."), 400)
    return payload, None


def admin_summary():
    store = read_store()
    users_by_id = {user["id"]: user for user in store["users"]}
    orders = sorted(
        store["orders"],
        key=lambda order: (order["created_at"], order["id"]),
        reverse=True,
    )
    login_events = sorted(
        store["login_events"],
        key=lambda event: (event["logged_in_at"], event["id"]),
        reverse=True,
    )
    active_carts = []
    for cart in sorted(
        store["carts"], key=lambda item: (item["updated_at"], item["id"]), reverse=True
    ):
        if not cart["items"]:
            continue
        user = users_by_id.get(cart["user_id"])
        if user is None:
            continue
        cart_items = []
        cart_total = 0.0
        for item in cart["items"]:
            unit_price = item_unit_price(item)
            line_total = round(unit_price * item["quantity"], 2)
            cart_total += line_total
            cart_items.append({
                "name": item["name"],
                "category": item["category"],
                "portion": item["portion"],
                "quantity": item["quantity"],
                "unit_price": round(unit_price, 2),
                "line_total": line_total,
            })
        active_carts.append({
            "registration_id": user["registration_id"],
            "pickup_location": cart["pickup_location"],
            "updated_at": format_local_timestamp(cart["updated_at"]),
            "items": cart_items,
            "total": round(cart_total, 2),
        })

    recent_orders = []
    for order in orders:
        user = users_by_id.get(order["user_id"])
        if user is None:
            continue
        recent_orders.append({
            "id": order["id"],
            "registration_id": user["registration_id"],
            "pickup_location": order["pickup_location"],
            "total": round(order["total"], 2),
            "created_at": format_local_timestamp(order["created_at"]),
            "items": [
                {
                    "name": item["name"],
                    "category": item["category"],
                    "portion": item["portion"],
                    "quantity": item["quantity"],
                    "base_price": round(item["base_price"], 2),
                }
                for item in order["items"]
            ],
        })

    now = datetime.now().astimezone()
    chart_start = now.date() - timedelta(days=6)
    daily = {}
    for order in store["orders"]:
        order_date = datetime.fromtimestamp(order["created_at"]).date()
        if order_date < chart_start or order_date > now.date():
            continue
        bucket = daily.setdefault(order_date.isoformat(), {"orders": 0, "revenue": 0.0})
        bucket["orders"] += 1
        bucket["revenue"] += order["total"]
    last_seven_days = []
    chart_days = []
    for offset in range(7):
        day = chart_start + timedelta(days=offset)
        bucket = daily.get(day.isoformat(), {"orders": 0, "revenue": 0.0})
        revenue = round(bucket["revenue"], 2)
        last_seven_days.append({
            "date": day.isoformat(),
            "label": day.strftime("%a"),
            "orders": bucket["orders"],
            "order_value": revenue,
        })
        chart_days.append({
            "date": day.isoformat(),
            "label": day.strftime("%a"),
            "orders": bucket["orders"],
            "revenue": revenue,
        })
    max_orders = max((day["orders"] for day in chart_days), default=0)
    max_revenue = max((day["revenue"] for day in chart_days), default=0)
    for day in chart_days:
        day["orders_height"] = round(day["orders"] / max_orders * 100) if max_orders else 0
        day["revenue_height"] = round(day["revenue"] / max_revenue * 100) if max_revenue else 0

    recent_sign_ins = []
    for event in login_events[:30]:
        user = users_by_id.get(event["user_id"])
        if user is not None:
            recent_sign_ins.append({
                "registration_id": user["registration_id"],
                "signed_in_at": format_local_timestamp(event["logged_in_at"]),
            })

    revenue = round(sum(order["total"] for order in store["orders"]), 2)
    stats = {
        "user_count": len(store["users"]),
        "login_count": len(store["login_events"]),
        "logged_in_users": len({event["user_id"] for event in store["login_events"]}),
        "order_count": len(store["orders"]),
        "active_cart_count": sum(bool(cart["items"]) for cart in store["carts"]),
        "revenue": revenue,
    }
    payload = {
        "generated_at": now.isoformat(timespec="seconds"),
        "totals": {
            "registered_accounts": stats["user_count"],
            "successful_sign_ins": stats["login_count"],
            "unique_signed_in_users": stats["logged_in_users"],
            "total_orders": stats["order_count"],
            "active_carts": stats["active_cart_count"],
            "all_time_order_value": revenue,
        },
        "last_7_days": last_seven_days,
        "active_carts": active_carts[:100],
        "recent_orders": recent_orders,
        "recent_sign_ins": recent_sign_ins,
    }
    return {
        "stats": stats,
        "chart_days": chart_days,
        "active_carts": active_carts[:100],
        "orders": recent_orders,
        "logins": recent_sign_ins,
        "payload": payload,
    }


@app.route("/")
@login_required
def home():
    return render_template(
        "index.html",
        registration_id=g.registration_id,
        csrf_token=csrf_token(),
        is_admin=is_admin(g.registration_id),
    )


@app.route("/admin")
@login_required
def admin_dashboard():
    if not is_admin(g.registration_id):
        abort(403)
    summary = admin_summary()
    stats = summary["stats"]
    chart_days = summary["chart_days"]
    for day in chart_days:
        day["date"] = datetime.strptime(day["date"], "%Y-%m-%d").strftime("%b %d")
    return render_template(
        "admin.html",
        stats=stats,
        chart_days=chart_days,
        active_carts=summary["active_carts"],
        orders=summary["orders"],
        logins=summary["logins"],
        admin_registration_id=g.registration_id,
        csrf_token=csrf_token(),
    )


@app.route("/api/admin/summary")
def admin_summary_api():
    user = get_current_user()
    if user is None:
        return jsonify(error="Admin login required. Sign in, then open this API URL."), 401
    if not is_admin(user["registration_id"]):
        return jsonify(error="Admin access required."), 403
    payload = admin_summary()["payload"]
    try:
        atomic_write_json(app.config["ADMIN_SNAPSHOT_PATH"], payload)
    except OSError:
        app.logger.exception("Unable to write the admin dashboard JSON snapshot")
        return jsonify(error="Could not save backend/dashboard_output.json. Check folder permissions."), 500
    return jsonify(payload)


@app.route("/api/cart", methods=["GET", "POST"])
@login_required
def user_cart():
    user_id = session["user_id"]
    store = read_store()
    cart = next((item for item in store["carts"] if item["user_id"] == user_id), None)
    if request.method == "GET":
        return jsonify(
            items=[
                {
                    "name": item["name"],
                    "category": item["category"],
                    "price": item["base_price"],
                    "portion": item["portion"],
                    "quantity": item["quantity"],
                }
                for item in (cart["items"] if cart else [])
            ],
            pickup_location=cart["pickup_location"] if cart else "",
        )

    require_csrf_token()
    payload, error = authenticated_json_body()
    if error:
        return error
    try:
        items = parse_cart_items(payload.get("items"))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    pickup_location = payload.get("pickup_location", "")
    if not isinstance(pickup_location, str) or (
        pickup_location and pickup_location not in PICKUP_LOCATIONS
    ):
        return jsonify(error="Select a valid canteen pickup location."), 400

    now = int(time.time())
    def save_cart(data):
        existing = next((item for item in data["carts"] if item["user_id"] == user_id), None)
        if existing is None:
            existing = {
                "id": next_id(data, "carts"),
                "user_id": user_id,
                "updated_at": now,
                "pickup_location": pickup_location,
                "items": items,
            }
            data["carts"].append(existing)
        else:
            existing.update(updated_at=now, pickup_location=pickup_location, items=items)
    update_store(save_cart)
    return jsonify(ok=True, item_count=sum(item["quantity"] for item in items))


@app.route("/api/orders", methods=["POST"])
@login_required
def create_order():
    require_csrf_token()
    payload, error = authenticated_json_body()
    if error:
        return error
    try:
        items = parse_cart_items(payload.get("items"))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    if not items:
        return jsonify(error="Add at least one item before placing an order."), 400
    pickup_location = payload.get("pickup_location")
    if not isinstance(pickup_location, str) or pickup_location not in PICKUP_LOCATIONS:
        return jsonify(error="Select a valid canteen pickup location."), 400

    total = round(sum(item_total(item) for item in items), 2)
    now = int(time.time())
    user_id = session["user_id"]
    def place_order(data):
        order_id = next_id(data, "orders")
        data["orders"].append({
            "id": order_id,
            "user_id": user_id,
            "pickup_location": pickup_location,
            "total": total,
            "created_at": now,
            "items": items,
        })
        cart = next((item for item in data["carts"] if item["user_id"] == user_id), None)
        if cart is not None:
            cart.update(updated_at=now, items=[])
        return order_id
    order_id = update_store(place_order)
    return jsonify(ok=True, order_id=order_id, total=total), 201


@app.route("/register", methods=["GET", "POST"])
def register():
    if "user_id" in session:
        return redirect(url_for("home"))
    error = None
    registration_id = ""
    if request.method == "POST":
        require_csrf_token()
        registration_id = request.form.get("registration_id", "").strip()
        password = request.form.get("password", "")
        if request.form.get("website", "").strip():
            return render_auth("register", "Unable to complete registration.")
        if not re.fullmatch(r"[0-9]{8}", registration_id):
            error = "Enter your 8-digit university registration ID."
        elif len(password) < 8 or len(password) > 128:
            error = "Choose a password between 8 and 128 characters."
        else:
            user_id = None
            now = int(time.time())
            remote_addr = request.remote_addr or "unknown"
            password_hash = generate_password_hash(password)
            def create_user(data):
                if any(user["registration_id"] == registration_id for user in data["users"]):
                    return None
                new_id = next_id(data, "users")
                data["users"].append({
                    "id": new_id,
                    "registration_id": registration_id,
                    "password_hash": password_hash,
                })
                data["login_events"].append({
                    "id": next_id(data, "login_events"),
                    "user_id": new_id,
                    "logged_in_at": now,
                })
                return new_id
            user_id = update_store(create_user)
            if user_id is None:
                error = "That registration ID already has an account. Try logging in."
            else:
                session.clear()
                session["user_id"] = user_id
                return redirect(url_for("home"))
    return render_auth("register", error, registration_id)


@app.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        return redirect(url_for("home"))
    error = None
    registration_id = ""
    if request.method == "POST":
        require_csrf_token()
        registration_id = request.form.get("registration_id", "").strip()
        password = request.form.get("password", "")
        captcha_answer = request.form.get("captcha_answer", "").strip()
        expected_answer = session.pop("captcha_answer", "")
        if request.form.get("website", "").strip():
            return render_auth("login", "Unable to complete login.")
        if not re.fullmatch(r"[0-9]{8}", registration_id):
            error = "Enter your 8-digit university registration ID."
        else:
            now = int(time.time())
            remote_addr = request.remote_addr or "unknown"
            store = read_store()
            if login_is_rate_limited(store, registration_id, remote_addr, now):
                error = "Too many attempts. Wait 10 minutes, then try again."
            elif (
                not captcha_answer.isdigit()
                or not expected_answer
                or not hmac.compare_digest(captcha_answer, expected_answer)
            ):
                update_store(
                    lambda data: record_failed_login(
                        data, registration_id, remote_addr, now
                    )
                )
                error = "The CAPTCHA answer is incorrect. Try again."
            else:
                user = next(
                    (item for item in store["users"]
                     if item["registration_id"] == registration_id),
                    None,
                )
                if user and check_password_hash(user["password_hash"], password):
                    def record_login(data):
                        data["login_attempts"] = [
                            attempt for attempt in data["login_attempts"]
                            if not (
                                attempt["registration_id"] == registration_id
                                and attempt["remote_addr"] == remote_addr
                            )
                        ]
                        data["login_events"].append({
                            "id": next_id(data, "login_events"),
                            "user_id": user["id"],
                            "logged_in_at": now,
                        })
                    update_store(record_login)
                    session.clear()
                    session["user_id"] = user["id"]
                    return redirect(url_for("home"))

                update_store(
                    lambda data: record_failed_login(
                        data, registration_id, remote_addr, now
                    )
                )
                error = "Registration ID or password is incorrect."
    return render_auth("login", error, registration_id)


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    require_csrf_token()
    session.clear()
    flash("You have been logged out.")
    return redirect(url_for("login"))


initialize_store()
