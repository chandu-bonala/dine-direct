"""Flask screen workflows backed exclusively by Cloud Firestore."""
import re
import hashlib
import json
import os
import secrets
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta, timezone
from functools import wraps
from urllib.parse import urljoin, urlparse
from uuid import uuid4

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from werkzeug.security import check_password_hash, generate_password_hash

from .firestore import add, document, get_db, now_iso, put, put_many, query
from .extensions import limiter
from .models import User
from .uploads import save_uploaded_image

main = Blueprint("main", __name__)
auth = Blueprint("auth", __name__, url_prefix="/auth")
customer = Blueprint("customer", __name__, url_prefix="/customer")
restaurant = Blueprint("restaurant", __name__, url_prefix="/restaurant")
admin = Blueprint("admin", __name__, url_prefix="/admin")
delivery = Blueprint("delivery", __name__, url_prefix="/delivery")


def rupees_to_paise(value):
    """Parse a rupee amount with up to two decimals into integer paise."""
    try:
        amount = Decimal((value or "").strip())
    except (InvalidOperation, AttributeError):
        return 0
    if not amount.is_finite() or amount <= 0:
        return 0
    paise = amount * 100
    if paise != paise.to_integral_value():
        return 0
    return int(paise)


def roles(*allowed):
    def decorate(fn):
        @wraps(fn)
        @login_required
        def wrapped(*args, **kwargs):
            if current_user.role not in allowed:
                abort(403)
            return fn(*args, **kwargs)
        return wrapped
    return decorate


def restaurant_by_owner(owner_id):
    found = query("restaurants", "owner_id", str(owner_id), limit=100)
    owned = [place for place in found if not place.get("sample")]
    if owned:
        return owned[0]
    demo_kitchen = next((place for place in found if place.get("slug") == "deccan-table"), None)
    return demo_kitchen or (found[0] if found else None)


def all_restaurants():
    return [place for place in query("restaurants", limit=200) if place.get("account_status") != "inactive"]


def menu_item(item_id):
    for place in all_restaurants():
        for item in place.get("items", []):
            if str(item.get("id")) == str(item_id):
                return dict(item, restaurant_id=place["id"], restaurant=place)
    return None


def dietary_item_error(item, preferences):
    """Deterministic profile checks; missing catalogue metadata fails closed."""
    diet = preferences.get("diet")
    allergens = {str(value).casefold().strip() for value in preferences.get("allergens", [])}
    if diet:
        category = item.get("dietary_category") or item.get("veg_type") or ("veg" if item.get("vegetarian") is True else None)
        if diet == "veg" and category not in ("veg", "jain"):
            return "This item is not verified as vegetarian."
        if diet == "jain" and not item.get("jain_friendly", category == "jain"):
            return "This item is not verified as Jain-friendly."
        if diet == "eggetarian" and category not in ("veg", "jain", "egg"):
            return "This item is not verified as eggetarian-compatible."
        if diet in ("veg", "jain", "eggetarian") and not category:
            return "Dietary information is missing for this item."
    if allergens:
        if "allergens" not in item or not isinstance(item.get("allergens"), list):
            return "Allergen information is unknown for this item, so it cannot be added with your saved allergy restrictions."
        present = allergens.intersection(str(value).casefold().strip() for value in item["allergens"])
        if present:
            return "This item lists an allergen from your saved restrictions."
    return None


def restaurant_orders(place_id, limit=100):
    return query("orders", "restaurant_id", str(place_id), "created_at", True, limit)


def as_datetime(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    return datetime.fromisoformat(str(value))


def safe_next(target):
    if not target:
        return None
    return target if urlparse(urljoin(request.host_url, target)).netloc == request.host else None


def coordinates(latitude, longitude, accuracy=None):
    """Validate and normalize a browser-provided map position."""
    try:
        lat, lng = float(latitude), float(longitude)
        accuracy_m = max(0.0, float(accuracy or 0))
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return {"lat": round(lat, 6), "lng": round(lng, 6), "accuracy_m": round(accuracy_m, 1)}


def production_mode():
    """Use one production check for Vercel and conventional Flask deployments."""
    return (
        str(current_app.config.get("APP_ENV", os.getenv("APP_ENV", ""))).lower() == "production"
        or str(current_app.config.get("FLASK_ENV", os.getenv("FLASK_ENV", ""))).lower() == "production"
        or os.getenv("VERCEL") == "1"
    )


def fresh_live_location(job, require_pickup=False):
    allowed_statuses = ("picked_up",) if require_pickup else ("assigned", "picked_up")
    if not job or not job.get("location_sharing") or job.get("status") not in allowed_statuses:
        return None
    point = job.get("live_location")
    if not point or not point.get("updated_at"):
        return None
    try:
        if datetime.now(timezone.utc) - as_datetime(point["updated_at"]) > timedelta(seconds=60):
            return None
    except (TypeError, ValueError):
        return None
    return point


def notify(user_id, kind, title, message, link=None):
    if user_id:
        add("notifications", {"user_id":str(user_id), "kind":kind, "title":title, "message":message, "link":link or "", "read":False, "created_at":now_iso()})


def customer_subscription(user_id):
    rows = query("subscriptions", "user_id", str(user_id), limit=100)
    now = datetime.now(timezone.utc)
    for sub in rows:
        if sub.get("audience") != "customer" or sub.get("status") not in ("active", "trial"):
            continue
        try:
            if as_datetime(sub["ends_at"]) > now:
                return sub
        except (KeyError, TypeError, ValueError):
            pass
    return None


def subscriptions_for(user_id):
    return query("subscriptions", "user_id", str(user_id), limit=100)


def start_subscription(user_id, plan, audience):
    if production_mode():
        return False
    active = customer_subscription(user_id) if audience == "customer" else None
    if audience == "restaurant":
        now = datetime.now(timezone.utc)
        for existing in subscriptions_for(user_id):
            try:
                if existing.get("audience") == "restaurant" and existing.get("status") in ("trial", "active") and as_datetime(existing["ends_at"]) > now:
                    return False
            except (KeyError, TypeError, ValueError):
                continue
    elif active:
        return False
    now = datetime.now(timezone.utc)
    sub = add("subscriptions", {"user_id":str(user_id), "plan_id":plan["id"], "plan_name":plan["name"], "audience":audience, "starts_at":now.isoformat(), "ends_at":(now + timedelta(days=30)).isoformat(), "status":"active", "amount":int(plan.get("monthly_price", 0)), "payment_provider":"development_mock", "payment_status":"simulated"})
    notify(user_id, "subscription", "Plan activated", f"{plan['name']} is active through {(now + timedelta(days=30)).strftime('%d %b %Y')}.", url_for("customer.membership") if audience == "customer" else url_for("restaurant.restaurant_dashboard"))
    return sub


def discount_for(code, subtotal, user_id):
    code = (code or "").strip().upper()
    if not code:
        return None, 0
    rows = query("coupons", "code", code, limit=1)
    if not rows:
        return "That offer code is not valid.", 0
    coupon = rows[0]
    if not coupon.get("active", True) or subtotal < int(coupon.get("minimum_subtotal", 0)):
        return "That offer is inactive or your order does not meet its minimum.", 0
    try:
        if coupon.get("expires_at") and as_datetime(coupon["expires_at"]) <= datetime.now(timezone.utc):
            return "That offer has expired.", 0
    except (ValueError, TypeError):
        return "That offer is not configured correctly.", 0
    used = coupon.get("used_by", [])
    if str(user_id) in used or len(used) >= int(coupon.get("usage_limit", 10**9)):
        return "That offer has already been used or reached its limit.", 0
    if coupon.get("discount_type") == "percent":
        discount = subtotal * min(100, int(coupon.get("value", 0))) // 100
    else:
        discount = int(coupon.get("value", 0))
    return None, min(subtotal, discount)


def checkout_credit(user_id, delivery_fee):
    sub = customer_subscription(user_id)
    if not sub:
        return 0
    plan = document("subscription_plans", sub.get("plan_id", "")) or {}
    per_order = int(plan.get("delivery_credit_per_order", 0))
    monthly_limit = int(plan.get("credit_order_limit", 0))
    if not per_order or not monthly_limit:
        return 0
    orders = query("orders", "customer_id", str(user_id), limit=100)
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    uses = sum(1 for order in orders if order.get("status") != "cancelled" and order.get("customer_credit", 0) and str(order.get("created_at", ""))[:7] == month)
    return min(delivery_fee, per_order) if uses < monthly_limit else 0


def issue_token(collection, user_id, endpoint):
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    put(collection, token_hash, {"user_id":str(user_id), "expires_at":(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), "used":False})
    link = url_for(endpoint, token=token, _external=True)
    return link


@main.get("/")
def home():
    places = [p for p in all_restaurants() if p.get("verified")]
    return render_template("home.html", restaurants=places[:6])


@main.get("/restaurants")
def browse():
    q = request.args.get("q", "").strip()
    places = [p for p in all_restaurants() if p.get("verified")]
    if q:
        needle = q.casefold()
        places = [p for p in places if needle in " ".join([p.get("name", ""), p.get("cuisine", ""), p.get("area", ""), *[i.get("name", "") for i in p.get("items", [])]]).casefold()]
    return render_template("browse.html", restaurants=places, q=q)


@main.get("/restaurants/<slug>")
def restaurant_detail(slug):
    place = next((p for p in all_restaurants() if p.get("slug") == slug and p.get("verified")), None)
    if not place:
        abort(404)
    # Keep this screen available before the optional composite review index is deployed.
    reviews = query("reviews", "restaurant_id", place["id"], limit=50)
    reviews.sort(key=lambda review: str(review.get("created_at", "")), reverse=True)
    user = document("users", current_user.id) if current_user.is_authenticated and current_user.role == "customer" else {}
    return render_template("restaurant.html", place=place, reviews=reviews, is_favorite=place["id"] in (user or {}).get("favorites", []))


@main.get("/plans")
def plans():
    rows = [p for p in query("subscription_plans", limit=100) if p.get("active", True)]
    return render_template("plans.html", plans=rows)


@main.post("/plans/<plan_id>/trial")
@login_required
def start_trial(plan_id):
    plan = document("subscription_plans", plan_id)
    if not plan or plan.get("audience") != "restaurant" or current_user.role != "restaurant" or plan.get("trial_days", 0) < 1:
        abort(403)
    if not restaurant_by_owner(current_user.id):
        flash("Submit your restaurant application before starting a plan trial.", "error")
        return redirect(url_for("restaurant.onboard"))
    subscriptions = query("subscriptions", "user_id", str(current_user.id), limit=100)
    now = datetime.now(timezone.utc)
    active = False
    for sub in subscriptions:
        try:
            active = active or (sub.get("status") in ("active", "trial") and as_datetime(sub["ends_at"]) > now)
        except (KeyError, TypeError, ValueError):
            continue
    if active:
        flash("You already have an active plan.", "error")
    else:
        add("subscriptions", {"user_id":str(current_user.id), "plan_id":plan_id, "plan_name":plan["name"], "audience":"restaurant", "starts_at":now.isoformat(), "ends_at":(now + timedelta(days=plan["trial_days"])).isoformat(), "status":"trial", "amount":int(plan.get("monthly_price", 0))})
        flash("Your sample trial has started. Paid renewal needs a payment provider.", "success")
    return redirect(url_for("restaurant.restaurant_dashboard"))


@main.post("/plans/<plan_id>/activate")
@login_required
def activate_plan(plan_id):
    plan = document("subscription_plans", plan_id) or abort(404)
    if not plan.get("active", True) or current_user.role != plan.get("audience"):
        abort(403)
    if plan.get("audience") == "restaurant" and not restaurant_by_owner(current_user.id):
        flash("Submit your restaurant application before choosing a plan.", "error")
        return redirect(url_for("restaurant.onboard"))
    sub = start_subscription(current_user.id, plan, plan["audience"])
    if not sub:
        flash("You already have an active plan, or plan payments are not available in production.", "error")
    else:
        flash("Development subscription activated. No real payment was taken.", "success")
    return redirect(url_for("customer.membership" if current_user.role == "customer" else "restaurant.subscription"))


@main.get("/how-it-works")
def how_it_works():
    return render_template("info.html", title="How it works", copy="Restaurants pay fixed subscriptions on eligible plans. Customers see item prices, packaging, estimated tax, and delivery charges before ordering.")


@main.get("/about")
def about():
    return render_template("info.html", title="About Dine Direct", copy="A Hyderabad-first food marketplace built around transparent pricing and local restaurant partnerships.")


@main.get("/faq")
def faq():
    return render_template("info.html", title="Frequently asked questions", copy="Delivery fees are shown before checkout. Sample restaurants are marked as development data.")


@main.get("/partners/<kind>")
def partner_info(kind):
    if kind not in ("restaurants", "delivery"):
        abort(404)
    return render_template("info.html", title=f"For {kind} partners", copy="Register to begin onboarding. Operational access starts after platform verification.")


@main.get("/policies/<name>")
def policy(name):
    titles = {"privacy":"Privacy policy", "terms":"Terms and conditions", "refunds":"Refund policy", "delivery":"Delivery policy"}
    if name not in titles:
        abort(404)
    return render_template("info.html", title=titles[name], copy="Policy content must be completed and reviewed for your operating entity before public launch.")


@main.route("/contact", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def contact():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        message = request.form.get("message", "").strip()
        if "@" not in email or len(message) < 5:
            flash("Add a valid email and a message before sending.", "error")
        else:
            add("contact_messages", {"email":email, "message":message, "status":"new", "created_at":now_iso()})
            flash("Thanks. Your message has been sent to the Dine Direct team.", "success")
            return redirect(url_for("main.contact"))
    return render_template("contact.html")


@auth.route("/register", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def register():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        role = request.form.get("role", "customer")
        if role not in ("customer", "restaurant", "delivery"):
            role = "customer"
        if len(name) < 2 or len(password) < 10 or "@" not in email:
            flash("Use a valid name and email, and a password with at least 10 characters.", "error")
        elif query("users", "email", email, limit=1):
            flash("An account with that email already exists.", "error")
        else:
            user_id = uuid4().hex
            data = {"name":name, "email":email, "password_hash":generate_password_hash(password), "role":role, "active":True, "verified":False, "session_version":0, "created_at":now_iso()}
            if role == "delivery":
                data["verification_status"] = "pending"
            put("users", user_id, data)
            login_user(User(user_id, data))
            link = issue_token("email_verifications", user_id, "auth.verify_email_token")
            if not production_mode():
                flash("Account created. Development email verification link: " + link, "success")
            else:
                flash("Account created. Email verification is unavailable until an email provider is configured.", "error")
            return redirect(url_for("main.home"))
    return render_template("auth.html", register=True)


@auth.route("/login", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def login():
    if request.method == "POST":
        users = query("users", "email", request.form.get("email", "").strip().lower(), limit=1)
        data = users[0] if users else None
        if data and data.get("active", True) and check_password_hash(data.get("password_hash", "!"), request.form.get("password", "")):
            login_user(User(data["id"], data), remember=True)
            return redirect(safe_next(request.args.get("next")) or url_for("main.home"))
        flash("Email or password is incorrect.", "error")
    return render_template("auth.html", register=False)


@auth.post("/logout")
@login_required
def logout():
    logout_user()
    flash("You are signed out.", "success")
    return redirect(url_for("main.home"))


@auth.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("3 per hour", methods=["POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        found = query("users", "email", email, limit=1)
        if found:
            if not production_mode():
                link = issue_token("password_resets", found[0]["id"], "auth.reset_password")
                flash("Development password reset link: " + link, "success")
            else:
                flash("If that account exists, reset instructions will be sent when email delivery is configured.", "success")
        else:
            flash("If that account exists, reset instructions will be sent when email delivery is configured.", "success")
    return render_template("account_token.html", mode="forgot")


@auth.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    record = document("password_resets", token_hash)
    if not record or record.get("used") or as_datetime(record["expires_at"]) <= datetime.now(timezone.utc):
        abort(400, "This password reset link is invalid or expired.")
    if request.method == "POST":
        password = request.form.get("password", "")
        if len(password) < 10:
            flash("Choose a password with at least 10 characters.", "error")
        else:
            user = document("users", record["user_id"]) or abort(404)
            user["password_hash"] = generate_password_hash(password)
            user["session_version"] = int(user.get("session_version", 0)) + 1
            put("users", user["id"], {key:value for key,value in user.items() if key != "id"})
            record["used"] = True
            put("password_resets", token_hash, {key:value for key,value in record.items() if key != "id"})
            flash("Password updated. Sign in with your new password.", "success")
            return redirect(url_for("auth.login"))
    return render_template("account_token.html", mode="reset")


@auth.get("/verify-email")
@login_required
@limiter.limit("3 per hour")
def resend_verification():
    user = document("users", current_user.id) or abort(404)
    if user.get("email_verified"):
        flash("Your email is already verified.", "success")
    elif production_mode():
        flash("Email verification is unavailable until an email provider is configured.", "error")
    else:
        link = issue_token("email_verifications", current_user.id, "auth.verify_email_token")
        flash("Development email verification link: " + link, "success")
    return redirect(request.referrer or url_for("main.home"))


@auth.get("/verify-email/<token>")
def verify_email_token(token):
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    record = document("email_verifications", token_hash)
    if not record or record.get("used") or as_datetime(record["expires_at"]) <= datetime.now(timezone.utc):
        abort(400, "This verification link is invalid or expired.")
    user = document("users", record["user_id"]) or abort(404)
    user["email_verified"] = True
    put("users", user["id"], {key:value for key,value in user.items() if key != "id"})
    record["used"] = True
    put("email_verifications", token_hash, {key:value for key,value in record.items() if key != "id"})
    flash("Email verified.", "success")
    return redirect(url_for("main.home"))


@customer.get("/cart")
@roles("customer")
def cart():
    lines = [(menu_item(iid), qty) for iid, qty in session.get("cart", {}).items()]
    lines = [(item, qty) for item, qty in lines if item and item.get("available") and item["restaurant"].get("is_open")]
    return render_template("cart.html", lines=lines)


@customer.get("/genie")
@roles("customer", "admin")
def genie():
    places = [p for p in all_restaurants() if p.get("verified") and p.get("is_open")]
    conversations = query("genie_conversations", "user_id", str(current_user.id), "updated_at", True, 20)
    dataset_places = [p for p in places if p.get("dataset_source") == "twiggy_genie_v1"]
    dataset_dishes = sum(len(p.get("items", [])) for p in dataset_places)
    profile = document("users", current_user.id) or {}
    return render_template("genie.html", restaurants=places, conversations=conversations,
                           preferences=profile.get("genie_preferences", {}),
                           gemini_ready=bool(current_app.config.get("GEMINI_API_KEY")),
                           dataset_restaurants=len(dataset_places), dataset_dishes=dataset_dishes,
                           available_restaurants=len(places),
                           available_dishes=sum(1 for place in places for item in place.get("items", []) if item.get("available")))


@customer.get("/genie/conversation/<conversation_id>")
@roles("customer", "admin")
def genie_conversation(conversation_id):
    conversation = document("genie_conversations", conversation_id)
    if not conversation or conversation.get("user_id") != str(current_user.id):
        abort(404)
    return jsonify(id=conversation_id, title=conversation.get("title", "Conversation"), messages=conversation.get("messages", []))


@customer.post("/genie/search")
@limiter.limit("15 per minute")
@roles("customer", "admin")
def genie_search():
    data = request.get_json(silent=True) or {}
    message = str(data.get("message", "")).strip()[:500]
    if not message:
        return jsonify(error="Tell Genie what you’d like help with."), 400
    profile = document("users", current_user.id) or {}
    preferences = profile.get("genie_preferences", {})
    conversation_id = str(data.get("conversation_id", ""))
    if not conversation_id:
        conversation_id = uuid4().hex
    conversation = document("genie_conversations", conversation_id)
    if conversation and conversation.get("user_id") != str(current_user.id):
        abort(404)
    conversation = conversation or {}
    history = list((conversation or {}).get("messages", []))[-38:]
    from .genie_ai import LANGUAGES, answer, interpret_request
    language_key = preferences.get("language", "en")
    language = LANGUAGES.get(language_key, "English")
    intent = interpret_request(message, history, language)
    language_key = str(intent.get("language", language_key)).lower()
    language = LANGUAGES.get(language_key, language)
    intent_name = str(intent.get("intent", "search")).lower()
    if intent_name in ("add", "remove", "replace", "set_quantity") and current_user.role != "customer":
        abort(403)
    pending_action = (conversation or {}).get("pending_action") or {}
    if pending_action.get("kind") == "cancel" and message.casefold().strip() in {"yes", "yes cancel", "confirm", "confirm cancel", "ஆம்", "हां", "हाँ"}:
        intent_name = "cancel_order"
    reply = ""
    candidates = []
    weather = None

    if intent_name == "insights":
        if current_user.role != "admin":
            abort(403)
        orders_data = query("orders", limit=1000)
        restaurants_data = query("restaurants", limit=500)
        users_data = query("users", limit=1000)
        ledger_data = query("financial_ledger", limit=1000)
        context = {
            "orders_sampled": len(orders_data),
            "order_statuses": {status: sum(1 for row in orders_data if row.get("status") == status) for status in sorted({str(row.get("status", "unknown")) for row in orders_data})},
            "food_value_paise": sum(int(row.get("food_subtotal", 0) or 0) for row in orders_data if row.get("status") != "cancelled"),
            "restaurants_sampled": len(restaurants_data),
            "verified_restaurants": sum(1 for row in restaurants_data if row.get("verified")),
            "active_users_sampled": sum(1 for row in users_data if row.get("active", True)),
            "ledger_rows_sampled": len(ledger_data),
            "estimated_delivery_subsidy_paise": sum(int(row.get("delivery_subsidy", 0) or 0) for row in ledger_data),
        }
        reply = answer(message, context, language, "Summarize these sampled admin metrics and give up to three practical suggestions. State that the figures are capped samples, not complete accounting.")
    elif intent_name == "reviews":
        places = [p for p in all_restaurants() if p.get("verified")]
        query_text = (str(intent.get("query") or "") + " " + message).casefold()
        place = next((p for p in places if p.get("name", "").casefold() in query_text), None)
        if not place and len(places) == 1:
            place = places[0]
        if place:
            reviews = query("reviews", "restaurant_id", place["id"], limit=100)
            review_records = [{"rating": row.get("rating"), "review": row.get("text", "")} for row in reviews]
            reply = answer(message, {"restaurant": place.get("name"), "reviews": review_records}, language, "Summarize only these real customer reviews, mentioning recurring positives and concerns. If there are no reviews, say so.")
        else:
            reply = answer(message, [p.get("name") for p in places[:30]], language, "Ask which restaurant's genuine customer reviews the user wants summarized.")
    elif intent_name in ("cancel_order", "track_order"):
        if current_user.role != "customer":
            abort(403)
        orders_data = query("orders", "customer_id", str(current_user.id), "created_at", True, 30)
        pending = (conversation or {}).get("pending_action") or {}
        confirm = message.casefold().strip() in {"yes", "yes cancel", "confirm", "confirm cancel", "ஆம்", "हां", "हाँ"}
        if intent_name == "cancel_order" and pending.get("kind") == "cancel" and confirm:
            order = document("orders", pending.get("order_id", ""))
            if order and order.get("customer_id") == str(current_user.id) and cancel_mock_order(order, str(current_user.id)):
                reply = answer(message, {"order": order.get("public_id"), "status": "cancelled", "payment": "simulated refund; no money moved"}, language, "Confirm the development order was cancelled and clearly say no money moved.")
                conversation["pending_action"] = None
            else:
                reply = "That order can no longer be cancelled here. Open its order page to see the available options."
        elif intent_name == "cancel_order":
            order = next((row for row in orders_data if row.get("status") == "placed"), None)
            if order:
                conversation_pending = {"kind": "cancel", "order_id": order["id"]}
                conversation["pending_action"] = conversation_pending
                reply = answer(message, {"order": order.get("public_id", order["id"]), "status": order.get("status")}, language, "Ask for explicit yes/no confirmation before cancelling this placed order.")
            else:
                reply = "I couldn’t find an order that is still eligible for cancellation. You can open your order history for details."
        else:
            order = orders_data[0] if orders_data else None
            if order:
                reply = answer(message, {"order": order.get("public_id", order["id"]), "restaurant": order.get("restaurant_name"), "status": order.get("status"), "status_history": order.get("status_history", [])}, language, "Give a concise support update using only this signed-in customer's most recent order. Link them to Order history for actions.")
            else:
                reply = "You don’t have an order yet. I can help find a meal from the available menus."
    else:
        query_text = str(intent.get("query") or message).strip()
        if intent_name == "recommend":
            query_text = ""
        if intent_name == "combo":
            query_text = str(intent.get("query") or "")
        terms = [term for term in re.findall(r"[\w₹]+", query_text.casefold()) if len(term) > 2 and term not in {"find", "show", "food", "dish", "meal", "with", "for", "the", "and", "something", "please", "vegetarian", "veggie", "vegan", "veg", "jain", "eggetarian", "nonveg", "under", "need", "want", "recommend"}]
        budget_paise = None
        try:
            if intent.get("budget_rupees") is not None:
                budget_paise = int(float(intent["budget_rupees"]) * 100)
        except (TypeError, ValueError, OverflowError):
            pass
        if budget_paise is None and preferences.get("budget") is not None:
            budget_paise = int(preferences["budget"]) * 100
        if intent_name == "combo" and budget_paise is None:
            reply = "What total budget should I use for your meal combo? For example, ‘build a combo under ₹500’."
            history.extend([{"role": "user", "text": message, "created_at": now_iso()}, {"role": "assistant", "text": reply, "created_at": now_iso()}])
            put("genie_conversations", conversation_id, {"user_id": str(current_user.id), "title": conversation.get("title") or message[:60] or "New conversation", "messages": history[-40:], "last_results": conversation.get("last_results", []), "pending_action": conversation.get("pending_action"), "updated_at": now_iso()})
            return jsonify(results=[], message=reply, conversation_id=conversation_id, intent=intent_name)
        requested_diet = intent.get("diet")
        diet = preferences.get("diet") or (requested_diet if requested_diet in ("veg", "jain", "eggetarian", "nonveg") else None)
        if not diet:
            if re.search(r"\b(vegetarian|veggie|vegan)\b", message, re.I):
                diet = "veg"
            elif re.search(r"\bjain\b", message, re.I):
                diet = "jain"
            elif re.search(r"\beggetarian\b", message, re.I):
                diet = "eggetarian"
            elif re.search(r"\b(non.?veg|meat)\b", message, re.I):
                diet = "nonveg"
        active_terms = {str(term).casefold() for term in preferences.get("allergens", []) if isinstance(term, str)}
        active_terms.update(str(term).casefold() for term in data.get("allergens", []) if isinstance(term, str))
        places = [p for p in all_restaurants() if p.get("verified") and p.get("is_open")]
        favorites = set(profile.get("favorites", [])) if current_user.role == "customer" else set()
        orders_data = query("orders", "customer_id", str(current_user.id), limit=100) if current_user.role == "customer" else []
        ordered_ids = {line.get("item_id") for order in orders_data for line in order.get("lines", [])}
        favorite_dishes = {line.get("item_name", "").casefold() for order in orders_data for line in order.get("lines", []) if line.get("item_id") in ordered_ids}
        mood = str(intent.get("mood", "")).casefold()
        meal_time = str(intent.get("meal_time", "")).casefold()
        if meal_time not in ("breakfast", "lunch", "snack", "dinner"):
            local_hour = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).hour
            meal_time = "breakfast" if 5 <= local_hour < 11 else "lunch" if 11 <= local_hour < 16 else "snack" if 16 <= local_hour < 19 else "dinner"
        weather_data = data.get("weather") or {}
        if data.get("weather_request"):
            point = coordinates(data.get("latitude"), data.get("longitude"))
            if point:
                try:
                    from urllib.parse import urlencode
                    from urllib.request import urlopen
                    weather_url = "https://api.open-meteo.com/v1/forecast?" + urlencode({"latitude": point["lat"], "longitude": point["lng"], "current": "temperature_2m,precipitation,weather_code", "timezone": "auto"})
                    with urlopen(weather_url, timeout=5) as response:
                        weather_data = json.loads(response.read(20000).decode("utf-8")).get("current", {})
                    weather = {"source": "Open-Meteo", "temperature_c": weather_data.get("temperature_2m"), "precipitation_mm": weather_data.get("precipitation"), "weather_code": weather_data.get("weather_code")}
                except Exception:
                    current_app.logger.info("Genie weather lookup unavailable")
                    weather_data = {}
        for place in places:
            for item in place.get("items", []):
                if not item.get("available"):
                    continue
                category = item.get("dietary_category") or item.get("veg_type") or ("veg" if item.get("vegetarian") is True else None)
                metadata_known = "allergens" in item and isinstance(item.get("allergens"), list)
                if diet == "veg" and category not in ("veg", "jain"):
                    continue
                if diet == "jain" and not item.get("jain_friendly", category == "jain"):
                    continue
                if diet == "eggetarian" and category not in ("veg", "jain", "egg"):
                    continue
                if diet == "nonveg" and category not in ("nonveg", "egg"):
                    continue
                if active_terms and (not metadata_known or active_terms.intersection(str(a).casefold() for a in item.get("allergens", []))):
                    continue
                if budget_paise is not None and int(item.get("price", 0)) > budget_paise:
                    continue
                haystack = " ".join([item.get("name", ""), item.get("description", ""), place.get("name", ""), place.get("cuisine", ""), place.get("area", "")]).casefold()
                if terms and not any(term in haystack for term in terms):
                    continue
                score = sum(2 for term in terms if term in haystack)
                if place["id"] in favorites:
                    score += 4
                if item.get("name", "").casefold() in favorite_dishes:
                    score += 3
                if mood and mood in {"happy", "celebration", "comfort", "tired", "light", "spicy", "sad"}:
                    mood_terms = {"comfort": ["biryani", "rice", "soup"], "light": ["salad", "idli", "fruit"], "spicy": ["spicy", "chilli", "masala"], "celebration": ["feast", "special", "biryani"], "tired": ["comfort", "rice", "noodles"], "sad": ["dessert", "chocolate", "comfort"], "happy": ["special", "dessert"]}.get(mood, [])
                    score += sum(1 for word in mood_terms if word in haystack)
                candidates.append({"id": item.get("id"), "name": item.get("name"), "price": int(item.get("price", 0)), "price_rupees": round(int(item.get("price", 0)) / 100, 2), "restaurant": place.get("name"), "restaurant_id": place["id"], "area": place.get("area", ""), "category": item.get("category", ""), "description": item.get("description", ""), "score": score, "url": url_for("customer.add_to_cart", item_id=item.get("id"))})
        candidates.sort(key=lambda row: (-row["score"], row["price"]))
        if intent_name == "combo" and budget_paise:
            combos = []
            by_place = {}
            for item in candidates:
                by_place.setdefault(item["restaurant_id"], []).append(item)
            for rows in by_place.values():
                picked, total, categories = [], 0, set()
                for item in sorted(rows, key=lambda row: row["price"]):
                    if len(picked) >= 3:
                        break
                    if total + item["price"] <= budget_paise and (item.get("category") not in categories or len(picked) < 2):
                        picked.append(item); total += item["price"]; categories.add(item.get("category"))
                if len(picked) >= 2:
                    combos.append({"name": f"{picked[0]['restaurant']} meal combo", "restaurant": picked[0]["restaurant"], "price": total, "items": picked, "kind": "combo"})
            candidates = sorted(combos, key=lambda row: row["price"])
        if intent_name == "clarify" or bool(intent.get("needs_clarification")):
            reply = answer(message, candidates[:5], language, str(intent.get("clarification") or "Ask one short, specific clarification before changing the bag."))
        elif intent_name in ("add", "remove", "replace", "set_quantity"):
            ordinal = re.search(r"\b(first|1st|second|2nd|third|3rd)\b", message.casefold())
            if ordinal and conversation:
                index = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2}[ordinal.group(1)]
                old_results = conversation.get("last_results", [])
                selected_id = old_results[index].get("id") if index < len(old_results) else None
                if selected_id:
                    candidates = [row for row in candidates if row.get("id") == selected_id] or [row for place in all_restaurants() for item in place.get("items", []) if item.get("id") == selected_id for row in [{"id": item["id"], "name": item["name"], "price": int(item["price"]), "restaurant": place["name"], "restaurant_id": place["id"], "url": url_for("customer.add_to_cart", item_id=item["id"])}]]
            item_query = str(intent.get("item", "")).casefold()
            if item_query:
                named = [row for row in candidates if item_query in row.get("name", "").casefold()]
                if named:
                    candidates = named
            if intent_name in ("add", "replace", "set_quantity") and candidates:
                item = candidates[0]
                quantity = max(1, min(20, int(intent.get("quantity", 1) or 1)))
                cart_data = dict(session.get("cart", {}))
                active_restaurants = {found["restaurant_id"] for iid in cart_data if (found := menu_item(iid))}
                if intent_name == "replace":
                    cart_data = {}
                if active_restaurants and item["restaurant_id"] not in active_restaurants and intent_name != "replace":
                    reply = "Your bag contains another restaurant. Say ‘replace my bag with this’ if you want to switch restaurants."
                else:
                    cart_data[item["id"]] = quantity if intent_name == "set_quantity" else min(20, int(cart_data.get(item["id"], 0)) + quantity)
                    session["cart"] = cart_data
                    if intent_name == "set_quantity":
                        reply = f"Set {item['name']} quantity to {quantity}. Review your bag before checkout."
                    elif intent_name == "replace":
                        reply = f"Replaced your bag with {quantity} × {item['name']}. Review it before checkout."
                    else:
                        reply = f"Added {quantity} × {item['name']} to your bag. Review it before checkout."
            elif intent_name == "remove" and candidates:
                item_id = candidates[0]["id"]
                cart_data = dict(session.get("cart", {}))
                cart_data.pop(item_id, None)
                session["cart"] = cart_data
                reply = f"Removed {candidates[0]['name']} from your bag."
            elif intent_name == "remove" and not candidates:
                if re.search(r"\b(clear|empty|remove all)\b.*\b(bag|cart)\b|\b(clear|empty) my (bag|cart)\b", message.casefold()):
                    session["cart"] = {}
                    reply = "I cleared your bag."
                else:
                    reply = "I couldn’t identify that item in your bag, so I left the bag unchanged. Tell me the dish name or ask me to clear the bag."
            elif not candidates:
                reply = "Which dish should I update? I couldn’t match that to an available menu item."
        elif intent_name == "recommend":
            weather_note = weather_data if weather_data else ("unavailable" if data.get("weather_request") else "not requested")
            reply = answer(message, candidates[:6], language, f"Recommend a few available dishes using the customer's favorite restaurants and order history where present. The current meal period is {meal_time}. Mood: {mood or 'not specified'}. Weather data: {weather_note}.")
        else:
            reply = answer(message, candidates[:8], language, "Find matching available menu items. Ask a concise clarifying question if the request is ambiguous or too broad.")
        if not reply:
            reply = "I couldn’t find a matching available dish. Try a dish name, cuisine, mood, or budget."
        if weather:
            reply += f" Weather suggestion based on Open-Meteo: {weather.get('temperature_c')}°C; verify conditions locally."
    history.extend([{"role": "user", "text": message, "created_at": now_iso()}, {"role": "assistant", "text": reply, "created_at": now_iso()}])
    put("genie_conversations", conversation_id, {"user_id": str(current_user.id), "title": (conversation or {}).get("title") or message[:60] or "New conversation", "messages": history[-40:], "last_results": candidates[:8], "pending_action": (conversation or {}).get("pending_action"), "updated_at": now_iso()})
    return jsonify(results=candidates[:8], message=reply, conversation_id=conversation_id, intent=intent_name, weather=weather)


@customer.post("/genie/image-search")
@roles("customer", "admin")
@limiter.limit("5 per minute")
def genie_image_search():
    upload = request.files.get("image")
    if not upload or not upload.filename:
        return jsonify(error="Choose a food photo first."), 400
    data = upload.stream.read(4 * 1024 * 1024 + 1)
    if len(data) > 4 * 1024 * 1024:
        return jsonify(error="Photos must be 4 MB or smaller."), 413
    from io import BytesIO
    from PIL import Image, UnidentifiedImageError
    try:
        image = Image.open(BytesIO(data))
        if image.width * image.height > 40_000_000:
            raise ValueError
        image.verify()
        image_type = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}.get(image.format)
        if not image_type:
            raise ValueError
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return jsonify(error="Upload a valid JPG, PNG, or WebP food photo."), 400
    from .genie_ai import identify_food_image
    query_text, note = identify_food_image(data, image_type)
    return jsonify(query=query_text, message=note)


@customer.post("/genie/add-combo")
@roles("customer")
def genie_add_combo():
    data = request.get_json(silent=True) or {}
    ids = [str(value) for value in data.get("item_ids", [])][:5]
    if len(ids) < 2 or len(set(ids)) != len(ids):
        return jsonify(error="Choose a valid meal combo."), 400
    found = [menu_item(item_id) for item_id in ids]
    if any(not item or not item.get("available") or not item["restaurant"].get("is_open") for item in found):
        return jsonify(error="A combo item is no longer available. Ask Genie for an updated combo."), 409
    if len({item["restaurant_id"] for item in found}) != 1:
        return jsonify(error="Combo items must come from one restaurant."), 400
    profile = document("users", current_user.id) or {}
    preferences = profile.get("genie_preferences", {})
    errors = [dietary_item_error(item, preferences) for item in found]
    if any(errors):
        return jsonify(error=next(error for error in errors if error)), 409
    cart_data = dict(session.get("cart", {}))
    active_restaurants = {item["restaurant_id"] for item_id in cart_data if (item := menu_item(item_id))}
    restaurant_id = found[0]["restaurant_id"]
    if active_restaurants and active_restaurants != {restaurant_id}:
        return jsonify(error="Your bag has items from another restaurant. Clear or replace it first."), 409
    for item in found:
        cart_data[item["id"]] = min(20, int(cart_data.get(item["id"], 0)) + 1)
    session["cart"] = cart_data
    return jsonify(ok=True, cart_count=sum(cart_data.values()), message="Combo items added to your bag. Review them before checkout.")
    history.extend([{"role":"user", "text":message, "created_at":now_iso()}, {"role":"assistant", "text":reply, "created_at":now_iso()}])
    put("genie_conversations", conversation_id, {"user_id":str(current_user.id), "title":(conversation or {}).get("title") or message[:60] or "New conversation", "messages":history[-40:], "updated_at":now_iso()})
    return jsonify(results=candidates[:8], message=reply, conversation_id=conversation_id)


@customer.route("/genie/preferences", methods=["GET", "POST"])
@roles("customer")
def genie_preferences():
    user = document("users", current_user.id) or abort(404)
    if request.method == "POST":
        diet = request.form.get("diet", "").strip().lower()
        if diet not in ("", "veg", "jain", "eggetarian", "nonveg"):
            abort(400)
        allergens = [part.strip()[:40].casefold() for part in request.form.get("allergens", "").split(",") if part.strip()][:20]
        budget = request.form.get("budget", "").strip()
        try:
            budget = min(100000, max(0, int(budget))) if budget else None
        except ValueError:
            budget = None
        language = request.form.get("language", "en").strip().lower()
        if language not in ("en", "hi", "te", "hinglish"):
            language = "en"
        user["genie_preferences"] = {"diet":diet or None, "allergens":allergens, "budget":budget, "language":language}
        put("users", user["id"], {key:value for key,value in user.items() if key != "id"})
        return redirect(url_for("customer.genie"))
    return jsonify(user.get("genie_preferences", {}))


@customer.get("/favorites")
@roles("customer")
def favorites():
    user = document("users", current_user.id) or abort(404)
    favorite_ids = set(user.get("favorites", []))
    return render_template("browse.html", restaurants=[p for p in all_restaurants() if p["id"] in favorite_ids], q="", favorites_view=True)


@customer.post("/favorites/<restaurant_id>")
@roles("customer")
def toggle_favorite(restaurant_id):
    place = document("restaurants", restaurant_id) or abort(404)
    user = document("users", current_user.id) or abort(404)
    favorite_ids = list(user.get("favorites", []))
    if restaurant_id in favorite_ids:
        favorite_ids.remove(restaurant_id)
        flash("Restaurant removed from favorites.", "success")
    else:
        favorite_ids.append(restaurant_id)
        flash("Restaurant saved to favorites.", "success")
    user["favorites"] = favorite_ids
    put("users", user["id"], {key:value for key,value in user.items() if key != "id"})
    return redirect(request.referrer or url_for("main.restaurant_detail", slug=place["slug"]))


@customer.route("/addresses", methods=["GET", "POST"])
@roles("customer")
def addresses():
    user = document("users", current_user.id) or abort(404)
    saved = list(user.get("saved_addresses", []))
    if request.method == "POST":
        address = request.form.get("address", "").strip() or request.form.get("saved_address", "").strip()
        label = request.form.get("label", "Home").strip()[:30]
        if len(address) < 8:
            flash("Enter a complete address.", "error")
        elif len(saved) >= 5:
            flash("You can save up to five addresses.", "error")
        elif address.casefold() not in [entry.get("address", "").casefold() for entry in saved]:
            saved.append({"id":uuid4().hex, "label":label or "Address", "address":address})
            user["saved_addresses"] = saved
            put("users", user["id"], {key:value for key,value in user.items() if key != "id"})
            flash("Address saved.", "success")
            return redirect(url_for("customer.addresses"))
    return render_template("addresses.html", addresses=saved)


@customer.post("/addresses/<address_id>/delete")
@roles("customer")
def delete_address(address_id):
    user = document("users", current_user.id) or abort(404)
    user["saved_addresses"] = [entry for entry in user.get("saved_addresses", []) if entry.get("id") != address_id]
    put("users", user["id"], {key:value for key,value in user.items() if key != "id"})
    flash("Address removed.", "success")
    return redirect(url_for("customer.addresses"))


@customer.get("/membership")
@roles("customer")
def membership():
    active = customer_subscription(current_user.id)
    subscriptions = [s for s in subscriptions_for(current_user.id) if s.get("audience") == "customer"]
    plan = document("subscription_plans", active.get("plan_id")) if active else None
    return render_template("membership.html", active=active, subscriptions=subscriptions, credit=plan.get("delivery_credit_per_order", 0) if plan else 0, credit_limit=plan.get("credit_order_limit", 0) if plan else 0)


@restaurant.get("/subscription")
@roles("restaurant")
def subscription_dashboard():
    subscriptions = [s for s in subscriptions_for(current_user.id) if s.get("audience") == "restaurant"]
    active = next((s for s in subscriptions if s.get("status") in ("active", "trial")), None)
    return render_template("restaurant_subscription.html", active=active, subscriptions=subscriptions)


@main.post("/subscriptions/<subscription_id>/cancel")
@login_required
def cancel_subscription(subscription_id):
    sub = document("subscriptions", subscription_id) or abort(404)
    if sub.get("user_id") != str(current_user.id) or sub.get("status") not in ("active", "trial"):
        abort(403)
    sub["status"] = "cancelled"
    sub["cancelled_at"] = now_iso()
    put("subscriptions", subscription_id, {key:value for key,value in sub.items() if key != "id"})
    notify(current_user.id, "subscription", "Plan cancelled", f"{sub.get('plan_name', 'Your plan')} has been cancelled.")
    flash("Subscription cancelled. No further mock renewals will be created.", "success")
    return redirect(url_for("customer.membership" if current_user.role == "customer" else "restaurant.subscription"))


@customer.get("/notifications")
@roles("customer", "restaurant", "delivery")
def customer_notifications():
    notifications = query("notifications", "user_id", str(current_user.id), "created_at", True, 100)
    return render_template("notifications.html", notifications=notifications)


@customer.post("/notifications/<notification_id>/read")
@roles("customer", "restaurant", "delivery")
def mark_notification_read(notification_id):
    note = document("notifications", notification_id) or abort(404)
    if note.get("user_id") != str(current_user.id):
        abort(404)
    note["read"] = True
    put("notifications", notification_id, {key:value for key,value in note.items() if key != "id"})
    return redirect(note.get("link") or url_for("customer.customer_notifications"))


@customer.post("/orders/<order_id>/review")
@roles("customer")
def review_order(order_id):
    order = document("orders", order_id) or abort(404)
    if order.get("customer_id") != str(current_user.id) or order.get("status") != "delivered":
        abort(403)
    if query("reviews", "order_id", order_id, limit=1):
        flash("You have already reviewed this order.", "error")
        return redirect(url_for("customer.order_detail", order_id=order_id))
    try:
        rating = int(request.form.get("rating", 0))
    except ValueError:
        rating = 0
    text = request.form.get("review", "").strip()[:1000]
    if rating not in range(1, 6):
        flash("Choose a rating from one to five stars.", "error")
    else:
        add("reviews", {"order_id":order_id, "customer_id":str(current_user.id), "restaurant_id":order["restaurant_id"], "customer_name":current_user.name, "rating":rating, "text":text, "created_at":now_iso()})
        place = document("restaurants", order["restaurant_id"])
        if place:
            notify(place.get("owner_id"), "review", "New customer review", f"A customer left a {rating}-star review.")
        flash("Thanks for sharing your experience.", "success")
    return redirect(url_for("customer.order_detail", order_id=order_id))


def cancel_mock_order(order, user_id):
    """Apply the development cancellation state and its related records."""
    payment_method = order.get("payment_method") or ("test" if order.get("payment_provider") == "development_mock" else "")
    if order.get("status") != "placed" or payment_method not in {"test", "cash_on_delivery"}:
        return False
    order["status"] = "cancelled"
    is_test_payment = payment_method == "test"
    order["payment_status"] = "refunded_mock" if is_test_payment else "not_due_cancelled"
    order.setdefault("status_history", []).append({"status": "cancelled", "created_at": now_iso()})
    put("orders", order["id"], {key: value for key, value in order.items() if key != "id"})
    ledger = document("financial_ledger", order["id"])
    if ledger:
        ledger["status"] = "simulated_refund" if is_test_payment else "cash_not_due_cancelled"
        put("financial_ledger", order["id"], {key: value for key, value in ledger.items() if key != "id"})
    for job in query("delivery_jobs", "order_id", order["id"], limit=1):
        job["status"] = "cancelled"
        put("delivery_jobs", job["id"], {key: value for key, value in job.items() if key != "id"})
    if order.get("coupon_code"):
        coupons = query("coupons", "code", order["coupon_code"], limit=1)
        if coupons:
            coupon = coupons[0]
            coupon["used_by"] = [uid for uid in coupon.get("used_by", []) if uid != str(user_id)]
            put("coupons", coupon["id"], {key: value for key, value in coupon.items() if key != "id"})
    if is_test_payment:
        add("refunds", {"order_id": order["id"], "customer_id": str(user_id), "amount": order.get("total", 0), "status": "simulated_refund", "reason": "Customer cancelled before restaurant acceptance.", "created_at": now_iso()})
    place = document("restaurants", order.get("restaurant_id", ""))
    if place:
        notify(place.get("owner_id"), "order", "Order cancelled", f"Order #{order.get('public_id', order['id'])} was cancelled.")
    return True


@customer.post("/orders/<order_id>/cancel")
@roles("customer")
def cancel_order(order_id):
    order = document("orders", order_id) or abort(404)
    if order.get("customer_id") != str(current_user.id):
        abort(404)
    if order.get("status") != "placed":
        flash("Orders can only be cancelled before the restaurant accepts them. Submit a refund request if the order was delivered.", "error")
        return redirect(url_for("customer.order_detail", order_id=order_id))
    payment_method = order.get("payment_method") or ("test" if order.get("payment_provider") == "development_mock" else "")
    if payment_method not in {"test", "cash_on_delivery"}:
        flash("A payment provider is required to refund this order.", "error")
        return redirect(url_for("customer.order_detail", order_id=order_id))
    cancel_mock_order(order, str(current_user.id))
    if payment_method == "cash_on_delivery":
        flash("Order cancelled before acceptance. No cash was due or collected.", "success")
    else:
        flash("Order cancelled. The development payment was marked as a simulated refund; no money moved.", "success")
    return redirect(url_for("customer.order_detail", order_id=order_id))


@customer.post("/orders/<order_id>/refund-request")
@roles("customer")
def refund_request(order_id):
    order = document("orders", order_id) or abort(404)
    if order.get("customer_id") != str(current_user.id) or order.get("status") not in ("delivered", "cancelled"):
        abort(403)
    if order.get("payment_method") == "cash_on_delivery":
        flash("Cash on delivery was not collected by the app. Contact support if you need help with this order.", "error")
        return redirect(url_for("customer.order_detail", order_id=order_id))
    if query("refunds", "order_id", order_id, limit=1):
        flash("A refund request already exists for this order.", "error")
    else:
        refund = add("refunds", {"order_id":order_id, "customer_id":str(current_user.id), "amount":order.get("total", 0), "status":"requested", "reason":request.form.get("reason", "").strip()[:1000], "created_at":now_iso()})
        order["refund_status"] = "requested"
        put("orders", order_id, {key:value for key,value in order.items() if key != "id"})
        notify(None, "refund", "Refund request received", f"Refund request for order #{order_id} is awaiting review.")
        flash("Refund request sent for review. This does not move money automatically.", "success")
    return redirect(url_for("customer.order_detail", order_id=order_id))


@customer.post("/cart/add/<item_id>")
@roles("customer")
def add_to_cart(item_id):
    item = menu_item(item_id)
    if not item:
        abort(404)
    wants_json = request.accept_mimetypes.best == "application/json"
    if not item.get("available") or not item["restaurant"].get("is_open"):
        if wants_json:
            return jsonify(ok=False, error="This item is currently unavailable."), 409
        flash("This item is currently unavailable.", "error")
    else:
        profile = document("users", current_user.id) or {}
        safety_error = dietary_item_error(item, profile.get("genie_preferences", {}))
        if safety_error:
            if wants_json:
                return jsonify(ok=False, error=safety_error), 409
            flash(safety_error, "error")
            return redirect(safe_next(request.referrer) or url_for("customer.genie"))
        cart_data = session.get("cart", {})
        active_restaurants = {
            existing["restaurant_id"] for iid in cart_data
            if (existing := menu_item(iid))
        }
        replace_cart = request.form.get("replace_cart", "").lower() == "true"
        if active_restaurants and item["restaurant_id"] not in active_restaurants and not replace_cart:
            if wants_json:
                return jsonify(
                    ok=False,
                    requires_replace=True,
                    error="Your bag has items from another restaurant. Replace it to continue?",
                ), 409
            flash("Your cart can include one restaurant at a time. Remove current items first.", "error")
        else:
            if replace_cart:
                cart_data = {}
            try:
                quantity = max(1, min(20, int(request.form.get("quantity", 1))))
            except (TypeError, ValueError):
                quantity = 1
            cart_data[str(item_id)] = min(20, int(cart_data.get(str(item_id), 0)) + quantity)
            session["cart"] = cart_data
            if wants_json:
                return jsonify(
                    ok=True,
                    message=f"{item['name']} added to your cart.",
                    cart_count=sum(cart_data.values()),
                )
            flash("Added to your cart.", "success")
    return redirect(safe_next(request.referrer) or url_for("main.restaurant_detail", slug=item["restaurant"]["slug"]))


@customer.post("/cart/update")
@roles("customer")
def update_cart():
    profile = document("users", current_user.id) or {}
    preferences = profile.get("genie_preferences", {})
    new_cart = {}
    for key, value in request.form.items():
        if key.startswith("qty_"):
            try:
                item_id, quantity = key[4:], max(0, min(20, int(value)))
            except ValueError:
                continue
            if quantity and menu_item(item_id):
                safety_error = dietary_item_error(menu_item(item_id), preferences)
                if safety_error:
                    flash(safety_error, "error")
                    return redirect(url_for("customer.cart"))
                new_cart[item_id] = quantity
    restaurant_ids = {menu_item(iid)["restaurant_id"] for iid in new_cart if menu_item(iid)}
    if len(restaurant_ids) > 1:
        flash("A cart can contain items from one restaurant. Your previous cart is unchanged.", "error")
    else:
        session["cart"] = new_cart
    return redirect(url_for("customer.cart"))


@customer.route("/checkout", methods=["GET", "POST"])
@roles("customer")
def checkout():
    profile_doc = document("users", current_user.id) or {}
    preferences = profile_doc.get("genie_preferences", {})
    entries = [(menu_item(iid), int(qty)) for iid, qty in session.get("cart", {}).items()]
    entries = [(item, qty) for item, qty in entries if item and item.get("available") and item["restaurant"].get("is_open")]
    safety_errors = [dietary_item_error(item, preferences) for item, _ in entries]
    if any(safety_errors):
        flash(next(error for error in safety_errors if error), "error")
        return redirect(url_for("customer.cart"))
    if not entries:
        flash("Your cart is empty or an item is unavailable.", "error")
        return redirect(url_for("main.browse"))
    restaurant_ids = {item["restaurant_id"] for item, _ in entries}
    if len(restaurant_ids) != 1:
        abort(400)
    place = entries[0][0]["restaurant"]
    subtotal = sum(item["price"] * qty for item, qty in entries)
    packaging = int(place.get("packaging_fee", 0))
    tax = round(subtotal * .05)
    delivery_fee, actual_delivery_cost = 4000, 6000
    code = request.values.get("coupon", "").strip().upper()
    coupon_error, coupon_discount = discount_for(code, subtotal, current_user.id)
    customer_credit = checkout_credit(current_user.id, delivery_fee)
    delivery_due = delivery_fee - customer_credit
    total = max(0, subtotal + packaging + tax + delivery_due - coupon_discount)
    if request.method == "POST":
        address = request.form.get("address", "").strip() or request.form.get("saved_address", "").strip()
        location = coordinates(
            request.form.get("delivery_latitude"), request.form.get("delivery_longitude"),
            request.form.get("delivery_accuracy"),
        )
        if not address and location:
            address = f"Pinned delivery location ({location['lat']}, {location['lng']})"
        if len(address) < 8:
            flash("Enter a complete delivery address.", "error")
            user = document("users", current_user.id) or {}
            return render_template("checkout.html", entries=entries, subtotal=subtotal, tax=tax, packaging=packaging, delivery=delivery_fee, total=total, addresses=user.get("saved_addresses", []), location=location, address_value=address, is_production=production_mode())
        latest = [(menu_item(iid), int(qty)) for iid, qty in session.get("cart", {}).items()]
        if any(not item or not item.get("available") or not item["restaurant"].get("is_open") for item, _ in latest) or len({item["restaurant_id"] for item, _ in latest if item}) != 1:
            flash("A menu item changed. Review your cart and try again.", "error")
            return redirect(url_for("customer.cart"))
        safety_errors = [dietary_item_error(item, preferences) for item, _ in latest]
        if any(safety_errors):
            flash(next(error for error in safety_errors if error), "error")
            return redirect(url_for("customer.cart"))
        subtotal = sum(item["price"] * qty for item, qty in latest)
        tax = round(subtotal * .05)
        code = request.form.get("coupon", "").strip().upper()
        coupon_error, coupon_discount = discount_for(code, subtotal, current_user.id)
        if coupon_error:
            flash(coupon_error, "error")
            user = document("users", current_user.id) or {}
            return render_template("checkout.html", entries=latest, subtotal=subtotal, tax=tax, packaging=packaging, delivery=delivery_fee, customer_credit=customer_credit, coupon_discount=0, coupon_code=code, total=subtotal+packaging+tax+delivery_fee-customer_credit, addresses=user.get("saved_addresses", []), coupon_error=coupon_error, location=location, address_value=address, is_production=production_mode())
        customer_credit = checkout_credit(current_user.id, delivery_fee)
        delivery_due = delivery_fee - customer_credit
        total = max(0, subtotal + packaging + tax + delivery_due - coupon_discount)
        order_id = uuid4().hex[:12].upper()
        payment_method = request.form.get("payment_method", "test").strip().lower()
        if payment_method not in {"test", "cash_on_delivery"}:
            flash("Choose a valid payment method.", "error")
            return redirect(url_for("customer.checkout"))
        if production_mode() and payment_method == "test":
            flash("Test payment checkout is available only outside production. Choose cash on delivery or contact support.", "error")
            return redirect(url_for("customer.checkout"))
        payment_status = "simulated" if payment_method == "test" else "cash_due_on_delivery"
        payment_provider = "development_mock" if payment_method == "test" else "cash_on_delivery"
        order = {"public_id":order_id, "customer_id":str(current_user.id), "customer_name":current_user.name, "restaurant_id":str(place["id"]), "restaurant_name":place["name"], "status":"placed", "status_history":[{"status":"placed", "created_at":now_iso()}], "payment_method":payment_method, "payment_status":payment_status, "payment_provider":payment_provider, "address":address, "delivery_location":location, "delivery_method":request.form.get("delivery_method", "Platform-arranged delivery"), "lines":[{"item_id":item["id"], "item_name":item["name"], "unit_price":item["price"], "quantity":qty} for item,qty in latest], "food_subtotal":subtotal, "tax_amount":tax, "packaging_fee":packaging, "platform_fee":0, "delivery_fee_customer":delivery_due, "delivery_fee_listed":delivery_fee, "customer_credit":customer_credit, "coupon_code":code, "coupon_discount":coupon_discount, "delivery_actual_cost":actual_delivery_cost, "delivery_cost_payer":"platform", "total":total, "created_at":now_iso()}
        user_doc = document("users", current_user.id) or {}
        if request.form.get("save_address") and address.casefold() not in [entry.get("address", "").casefold() for entry in user_doc.get("saved_addresses", [])]:
            addresses = list(user_doc.get("saved_addresses", []))
            if len(addresses) < 5:
                addresses.append({"id":uuid4().hex, "label":request.form.get("address_label", "Home")[:30], "address":address, "location":location})
                user_doc["saved_addresses"] = addresses
                put("users", current_user.id, {key:value for key,value in user_doc.items() if key != "id"})
        job_id = uuid4().hex
        put_many([
            ("orders", order_id, order),
            ("delivery_jobs", job_id, {"order_id":order_id, "partner_id":None, "status":"unassigned", "delivery_cost":actual_delivery_cost, "restaurant_id":str(place["id"]), "pickup_location":place.get("location"), "destination_location":location, "created_at":now_iso()}),
            ("financial_ledger", order_id, {"order_id":order_id, "customer_charge":total, "food_subtotal":subtotal, "tax_amount":tax, "packaging_fee":packaging, "platform_fee_revenue":0, "delivery_customer_charge":delivery_due, "delivery_credit":customer_credit, "delivery_actual_cost":actual_delivery_cost, "delivery_subsidy":max(0, actual_delivery_cost-delivery_due), "status":"simulation_only" if payment_method == "test" else "cash_due_on_delivery", "provider":payment_provider, "created_at":now_iso()}),
        ])
        if customer_credit:
            notify(current_user.id, "membership", "Delivery benefit used", f"₹{customer_credit/100:.2f} of your delivery credit was applied.", url_for("customer.membership"))
        if code and coupon_discount:
            coupons = query("coupons", "code", code, limit=1)
            if coupons:
                coupon = coupons[0]
                used_by = list(coupon.get("used_by", []))
                if str(current_user.id) not in used_by:
                    used_by.append(str(current_user.id))
                    put("coupons", coupon["id"], {**{key:value for key,value in coupon.items() if key != "id"}, "used_by":used_by})
        notify(place.get("owner_id"), "order", "New order", f"Order #{order_id} is waiting for your review.", url_for("restaurant.restaurant_dashboard"))
        session["cart"] = {}
        flash("Test order placed. No real payment was taken.", "success") if payment_method == "test" else flash("Order placed. Pay the delivery partner in cash when it arrives.", "success")
        return redirect(url_for("customer.order_detail", order_id=order_id))
    user = document("users", current_user.id) or {}
    return render_template("checkout.html", entries=entries, subtotal=subtotal, tax=tax, packaging=packaging, delivery=delivery_fee, customer_credit=customer_credit, coupon_discount=coupon_discount, coupon_code=code, total=total, addresses=user.get("saved_addresses", []), coupon_error=coupon_error, is_production=production_mode())


@customer.get("/orders")
@roles("customer")
def orders():
    rows = query("orders", "customer_id", str(current_user.id), "created_at", True, 100)
    return render_template("orders.html", orders=rows)


@customer.get("/orders/<order_id>")
@roles("customer")
def order_detail(order_id):
    order = document("orders", order_id)
    if not order or order.get("customer_id") != str(current_user.id):
        abort(404)
    has_review = bool(query("reviews", "order_id", order_id, limit=1))
    refund_rows = query("refunds", "order_id", order_id, limit=1)
    delivery_rows = query("delivery_jobs", "order_id", order_id, limit=1)
    delivery_job = delivery_rows[0] if delivery_rows else None
    if delivery_job:
        delivery_job["live_location"] = fresh_live_location(delivery_job, require_pickup=True)
    return render_template("order_detail.html", order=order, has_review=has_review, refund=refund_rows[0] if refund_rows else None, delivery_job=delivery_job, tile_url=current_app.config.get("OSM_TILE_URL"))


@customer.get("/orders/<order_id>/tracking")
@roles("customer")
def order_tracking(order_id):
    order = document("orders", order_id)
    if not order or order.get("customer_id") != str(current_user.id):
        abort(404)
    rows = query("delivery_jobs", "order_id", order_id, limit=1)
    job = rows[0] if rows else None
    active = job and job.get("status") in ("assigned", "picked_up")
    live = fresh_live_location(job, require_pickup=True)
    internal_live = fresh_live_location(job)
    if active and job.get("location_sharing") and not internal_live:
        job["live_location"] = None
        job["location_sharing"] = False
        put("delivery_jobs", job["id"], {key:value for key,value in job.items() if key != "id"})
    return jsonify({
        "status": job.get("status") if job else "unassigned",
        "order_status": order.get("status"),
        "status_history": order.get("status_history", []),
        "partner_assigned_at": (job or {}).get("updated_at") if job and job.get("status") in ("assigned", "picked_up", "delivered") else None,
        "live_location": live,
        "sharing": bool(live),
        "updated_at": (live or {}).get("updated_at") if active else None,
    })


@restaurant.get("/")
@roles("restaurant")
def restaurant_dashboard():
    place = restaurant_by_owner(current_user.id)
    orders = restaurant_orders(place["id"]) if place else []
    subscriptions = [s for s in subscriptions_for(current_user.id) if s.get("audience") == "restaurant" and s.get("status") in ("active", "trial")]
    return render_template("restaurant_dashboard.html", place=place, orders=orders, subscription=subscriptions[0] if subscriptions else None)


@restaurant.route("/onboard", methods=["GET", "POST"])
@roles("restaurant")
def onboard():
    if restaurant_by_owner(current_user.id):
        return redirect(url_for("restaurant.restaurant_dashboard"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if len(name) < 3:
            flash("Restaurant name must have at least three characters.", "error")
        elif not request.form.get("address", "").strip():
            flash("Add the full restaurant pickup address for delivery partners.", "error")
        elif not coordinates(request.form.get("pickup_latitude"), request.form.get("pickup_longitude")):
            flash("Set the restaurant pickup pin using the map or your live location.", "error")
        else:
            image_url = request.form.get("restaurant_image_url", "").strip()
            image_upload = request.files.get("restaurant_image")
            if image_url:
                parsed_image_url = urlparse(image_url)
                if parsed_image_url.scheme != "https" or not parsed_image_url.netloc or parsed_image_url.username or parsed_image_url.password:
                    flash("Restaurant photo links must be valid HTTPS URLs.", "error")
                    return render_template("onboard.html")
            if image_upload and image_upload.filename:
                try:
                    image_url = save_uploaded_image(image_upload, "restaurants")
                except ValueError as error:
                    flash(str(error), "error")
                    return render_template("onboard.html")
            slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") + "-" + uuid4().hex[:5]
            pickup_location = coordinates(request.form.get("pickup_latitude"), request.form.get("pickup_longitude"))
            add("restaurants", {"owner_id":str(current_user.id), "name":name, "slug":slug, "description":request.form.get("description", "").strip(), "cuisine":request.form.get("cuisine", "Indian").strip(), "area":request.form.get("area", "Hyderabad").strip(), "address":request.form.get("address", "").strip(), "location":pickup_location, "image_url":image_url, "verified":False, "application_status":"pending", "is_open":False, "packaging_fee":0, "items":[], "created_at":now_iso()})
            flash("Application submitted. The team will review it shortly.", "success")
            return redirect(url_for("restaurant.restaurant_dashboard"))
    return render_template("onboard.html")


@restaurant.route("/menu", methods=["GET", "POST"])
@roles("restaurant")
def menu_manage():
    place = restaurant_by_owner(current_user.id)
    if not place:
        return redirect(url_for("restaurant.onboard"))
    if not place.get("verified"):
        abort(403)
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        price = rupees_to_paise(request.form.get("price", "0"))
        if not name or price < 1:
            flash("Enter an item name and a valid price in rupees (up to two decimal places).", "error")
        else:
            image_url = request.form.get("image_url", "").strip()
            image_upload = request.files.get("image")
            if image_upload and image_upload.filename:
                try:
                    image_url = save_uploaded_image(image_upload, "menu")
                except ValueError as error:
                    flash(str(error), "error")
                    return render_template("menu_manage.html", place=place)
            if image_url and not image_url.startswith(("https://", "/static/uploads/")):
                flash("Menu image links must use HTTPS or be an uploaded image.", "error")
                return render_template("menu_manage.html", place=place)
            place.setdefault("items", []).append({"id":uuid4().hex, "name":name, "description":request.form.get("description", "").strip(), "category":request.form.get("category", "Popular").strip(), "price":price, "available":True, "vegetarian":bool(request.form.get("vegetarian")), "image_url":image_url})
            put("restaurants", place["id"], {key:value for key,value in dict.items(place) if key != "id"})
            flash("Menu item added.", "success")
            return redirect(url_for("restaurant.menu_manage"))
    return render_template("menu_manage.html", place=place)


@restaurant.post("/menu/<item_id>/edit")
@roles("restaurant")
def edit_menu_item(item_id):
    place = restaurant_by_owner(current_user.id) or abort(404)
    if not place.get("verified"):
        abort(403)
    name = request.form.get("name", "").strip()
    image_url = request.form.get("image_url", "").strip()
    image_upload = request.files.get("image")
    price = rupees_to_paise(request.form.get("price", "0"))
    for item in place.get("items", []):
        if str(item.get("id")) == item_id:
            if len(name) < 2 or price < 1:
                flash("Add an item name and a valid price in rupees (up to two decimal places).", "error")
                return redirect(url_for("restaurant.menu_manage"))
            if image_upload and image_upload.filename:
                try:
                    image_url = save_uploaded_image(image_upload, "menu")
                except ValueError as error:
                    flash(str(error), "error")
                    return redirect(url_for("restaurant.menu_manage"))
            elif not image_url:
                image_url = item.get("image_url", "")
            if image_url and not image_url.startswith(("https://", "/static/uploads/")):
                flash("Menu image links must use HTTPS.", "error")
                return redirect(url_for("restaurant.menu_manage"))
            item.update({"name":name, "price":price, "description":request.form.get("description", "").strip(), "category":request.form.get("category", "Popular").strip(), "image_url":image_url})
            put("restaurants", place["id"], {key:value for key,value in dict.items(place) if key != "id"})
            flash("Menu item updated.", "success")
            return redirect(url_for("restaurant.menu_manage"))
    abort(404)


@restaurant.post("/open-status")
@roles("restaurant")
def toggle_open():
    place = restaurant_by_owner(current_user.id) or abort(404)
    if not place.get("verified"):
        abort(403)
    place["is_open"] = not place.get("is_open", False)
    put("restaurants", place["id"], {key:value for key,value in dict.items(place) if key != "id"})
    flash("Restaurant is now " + ("open for orders." if place["is_open"] else "closed to new orders."), "success")
    return redirect(url_for("restaurant.restaurant_dashboard"))


@restaurant.post("/location")
@roles("restaurant")
def update_restaurant_location():
    place = restaurant_by_owner(current_user.id) or abort(404)
    address = request.form.get("address", "").strip()
    location = coordinates(request.form.get("pickup_latitude"), request.form.get("pickup_longitude"))
    if len(address) < 8 or not location:
        flash("Enter the full pickup address and set its map pin before saving.", "error")
        return redirect(url_for("restaurant.restaurant_dashboard"))
    place["address"] = address
    place["location"] = location
    put("restaurants", place["id"], {key:value for key,value in dict.items(place) if key != "id"})
    flash("Restaurant pickup address and map pin saved. Delivery routes will use this location.", "success")
    return redirect(url_for("restaurant.restaurant_dashboard"))


@restaurant.post("/menu/<item_id>/availability")
@roles("restaurant")
def toggle_item(item_id):
    place = restaurant_by_owner(current_user.id) or abort(404)
    if not place.get("verified"):
        abort(403)
    for item in place.get("items", []):
        if str(item.get("id")) == item_id:
            item["available"] = not item.get("available", True)
            put("restaurants", place["id"], {key:value for key,value in dict.items(place) if key != "id"})
            flash("Menu availability updated.", "success")
            return redirect(url_for("restaurant.menu_manage"))
    abort(404)


@restaurant.post("/orders/<order_id>/status")
@roles("restaurant")
def update_order(order_id):
    place = restaurant_by_owner(current_user.id) or abort(404)
    order = document("orders", order_id) or abort(404)
    if order.get("restaurant_id") != place["id"]:
        abort(404)
    transitions = {"placed":"accepted", "accepted":"preparing", "preparing":"ready"}
    if order.get("status") not in transitions:
        abort(400)
    order["status"] = transitions[order["status"]]
    order.setdefault("status_history", []).append({"status":order["status"], "created_at":now_iso()})
    put("orders", order_id, {key:value for key,value in order.items() if key != "id"})
    add("audit_logs", {"actor_id":str(current_user.id), "action":"order_status", "target":order_id, "status":order["status"], "created_at":now_iso()})
    notify(order.get("customer_id"), "order", "Order update", f"Your order is now {order['status'].replace('_', ' ')}.", url_for("customer.order_detail", order_id=order_id))
    flash("Order status updated.", "success")
    return redirect(url_for("restaurant.restaurant_dashboard"))


@admin.get("/")
@roles("admin")
def admin_dashboard():
    restaurants = all_restaurants()
    orders = sorted(query("orders", limit=500), key=lambda row: str(row.get("created_at", "")), reverse=True)
    ledger = query("financial_ledger", limit=500)
    refunds = query("refunds", limit=200)
    users = query("users", limit=500)
    metrics = {
        "restaurants": len(restaurants),
        "pending_restaurants": sum(1 for p in restaurants if not p.get("verified") and p.get("application_status", "pending") != "rejected"),
        "delivery_partners": sum(1 for u in users if u.get("role") == "delivery" and u.get("verified")),
        "pending_delivery": sum(1 for u in users if u.get("role") == "delivery" and not u.get("verified") and u.get("verification_status", "pending") != "rejected"),
        "orders": len(orders),
        "open_orders": sum(1 for o in orders if o.get("status") not in ("delivered", "cancelled")),
        "delivered_orders": sum(1 for o in orders if o.get("status") == "delivered"),
        "food_gmv": sum(int(o.get("food_subtotal", 0)) for o in orders if o.get("status") != "cancelled"),
        "customer_charges": sum(int(row.get("customer_charge", 0)) for row in ledger),
        "delivery_subsidy": sum(int(row.get("delivery_subsidy", 0)) for row in ledger),
        "refunds": sum(1 for r in refunds if r.get("status") == "requested"),
        "active_coupons": sum(1 for c in query("coupons", limit=200) if c.get("active", True)),
    }
    return render_template(
        "admin_dashboard.html", metrics=metrics, recent_orders=orders[:8],
        pending_restaurants=metrics["pending_restaurants"],
        pending_delivery=metrics["pending_delivery"],
    )


@admin.get("/analytics")
@roles("admin")
def analytics():
    orders = query("orders", order_by="created_at", descending=True, limit=1000)
    ledger = query("financial_ledger", order_by="created_at", descending=True, limit=1000)
    users = query("users", order_by="created_at", descending=True, limit=1000)
    restaurant_records = query("restaurants", order_by="created_at", descending=True, limit=500)
    restaurants = {p["id"]: p for p in restaurant_records}
    status_counts = {}
    performance = {}
    for order in orders:
        status = order.get("status", "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
        restaurant_id = order.get("restaurant_id", "")
        row = performance.setdefault(restaurant_id, {
            "name": order.get("restaurant_name") or restaurants.get(restaurant_id, {}).get("name", "Restaurant"),
            "orders": 0, "food_value": 0,
        })
        row["orders"] += 1
        if status != "cancelled":
            row["food_value"] += int(order.get("food_subtotal", 0))
    performance = sorted(performance.values(), key=lambda row: row["food_value"], reverse=True)
    today = datetime.now(timezone.utc).date()
    labels = [(today - timedelta(days=offset)).isoformat() for offset in range(89, -1, -1)]
    user_daily = {label:0 for label in labels}
    restaurant_daily = {label:0 for label in labels}
    order_daily = {label:0 for label in labels}
    food_daily = {label:0 for label in labels}

    def analytics_day(value):
        try:
            if isinstance(value, datetime):
                return value.date().isoformat()
            if hasattr(value, "isoformat"):
                return value.isoformat()[:10]
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date().isoformat()
        except (TypeError, ValueError, OverflowError):
            return None

    for user in users:
        day = analytics_day(user.get("created_at"))
        if day in user_daily:
            user_daily[day] += 1
    for place in restaurant_records:
        day = analytics_day(place.get("created_at"))
        if day in restaurant_daily:
            restaurant_daily[day] += 1
    for order in orders:
        day = analytics_day(order.get("created_at"))
        if day in order_daily:
            order_daily[day] += 1
            if order.get("status") != "cancelled":
                food_daily[day] += int(order.get("food_subtotal", 0) or 0)
    role_counts = {role:sum(1 for user in users if user.get("role") == role and user.get("active", True)) for role in ("customer", "restaurant", "delivery", "admin")}
    active_restaurants = sum(1 for place in restaurant_records if place.get("verified") and place.get("account_status") != "inactive")
    active_orders = [order for order in orders if order.get("status") != "cancelled"]
    average_order_value = round(sum(int(order.get("food_subtotal", 0) or 0) for order in active_orders) / len(active_orders)) if active_orders else 0
    return render_template(
        "admin_analytics.html", status_counts=status_counts, performance=performance[:10],
        order_count=len(orders), food_gmv=sum(int(o.get("food_subtotal", 0)) for o in orders if o.get("status") != "cancelled"),
        customer_charges=sum(int(row.get("customer_charge", 0)) for row in ledger),
        delivery_subsidy=sum(int(row.get("delivery_subsidy", 0)) for row in ledger),
        ledger_count=len(ledger), role_counts=role_counts, active_restaurants=active_restaurants,
        average_order_value=average_order_value, active_users=sum(role_counts.values()),
        chart_data={"labels":labels, "users":[user_daily[day] for day in labels],
                    "restaurants":[restaurant_daily[day] for day in labels],
                    "orders":[order_daily[day] for day in labels],
                    "food_value":[food_daily[day] for day in labels]},
    )


@admin.get("/applications")
@roles("admin")
def applications():
    restaurants = all_restaurants()
    pending_restaurants = [p for p in restaurants if not p.get("verified") and p.get("application_status", "pending") != "rejected"]
    rejected_restaurants = [p for p in restaurants if p.get("application_status") == "rejected"]
    partners = query("users", "role", "delivery", limit=500)
    pending_delivery = [u for u in partners if not u.get("verified") and u.get("verification_status", "pending") != "rejected"]
    rejected_delivery = [u for u in partners if u.get("verification_status") == "rejected"]
    return render_template(
        "admin_applications.html", restaurants=pending_restaurants,
        rejected_restaurants=rejected_restaurants, delivery_partners=pending_delivery,
        rejected_delivery=rejected_delivery,
    )


@admin.get("/orders")
@roles("admin")
def orders_console():
    orders = sorted(query("orders", limit=1000), key=lambda row: str(row.get("created_at", "")), reverse=True)
    return render_template("admin_orders.html", orders=orders)


@admin.get("/refunds")
@roles("admin")
def refunds_console():
    refunds = sorted(query("refunds", limit=500), key=lambda row: str(row.get("created_at", "")), reverse=True)
    return render_template("admin_refunds.html", refunds=refunds)


@admin.get("/catalog")
@roles("admin")
def catalog():
    plans = query("subscription_plans", limit=200)
    coupons = query("coupons", limit=500)
    for coupon in coupons:
        coupon["display_value"] = coupon.get("value", 0) / 100 if coupon.get("discount_type") == "fixed" else coupon.get("value", 0)
    return render_template("admin_catalog.html", plans=plans, coupons=coupons)


@admin.get("/inbox")
@roles("admin")
def inbox():
    messages = sorted(query("contact_messages", limit=500), key=lambda row: str(row.get("created_at", "")), reverse=True)
    return render_template("admin_inbox.html", messages=messages)


@admin.get("/audit")
@roles("admin")
def audit():
    entries = sorted(query("audit_logs", limit=500), key=lambda row: str(row.get("created_at", "")), reverse=True)
    return render_template("admin_audit.html", entries=entries)


@admin.get("/users")
@roles("admin")
def user_management():
    users = sorted(query("users", limit=1000), key=lambda row: str(row.get("created_at", "")), reverse=True)
    restaurants = {place.get("owner_id"): place for place in query("restaurants", limit=500)}
    for user in users:
        user["restaurant"] = restaurants.get(user["id"])
    return render_template("admin_users.html", users=users)


@admin.post("/users")
@roles("admin")
def create_managed_user():
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    role = request.form.get("role", "")
    restaurant_name = request.form.get("restaurant_name", "").strip()
    cuisine = request.form.get("cuisine", "Indian").strip() or "Indian"
    area = request.form.get("area", "Hyderabad").strip() or "Hyderabad"
    if (not 2 <= len(name) <= 120 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
            or len(password) < 10 or role not in ("customer", "restaurant", "delivery", "admin")):
        flash("Enter a name, valid email, role and password of at least 10 characters.", "error")
        return redirect(url_for("admin.user_management"))
    if query("users", "email", email, limit=1):
        flash("An account with that email already exists.", "error")
        return redirect(url_for("admin.user_management"))
    if role == "restaurant" and not 3 <= len(restaurant_name) <= 120:
        flash("Restaurant accounts need a restaurant name with at least 3 characters.", "error")
        return redirect(url_for("admin.user_management"))

    user_id = uuid4().hex
    now = now_iso()
    user_data = {
        "name":name, "email":email, "password_hash":generate_password_hash(password),
        "role":role, "active":True, "verified":role in ("restaurant", "delivery", "admin"),
        "email_verified":True, "session_version":0, "created_at":now,
        "created_by_admin":str(current_user.id),
    }
    writes = [("users", user_id, user_data)]
    if role == "delivery":
        user_data["verification_status"] = "approved"
    if role == "restaurant":
        slug = re.sub(r"[^a-z0-9]+", "-", restaurant_name.lower()).strip("-") + "-" + uuid4().hex[:5]
        restaurant_id = uuid4().hex
        writes.append(("restaurants", restaurant_id, {
            "owner_id":user_id, "name":restaurant_name, "slug":slug,
            "description":"Restaurant account created by an administrator.",
            "cuisine":cuisine, "area":area, "address":"", "location":None,
            "image_url":"", "verified":True, "application_status":"approved",
            "account_status":"active", "is_open":False, "packaging_fee":0,
            "items":[], "created_at":now,
        }))
    put_many(writes)
    add("audit_logs", {"actor_id":str(current_user.id), "action":"admin_create_user", "target":user_id, "status":role, "created_at":now})
    flash(f"{role.capitalize()} account created for {email}.", "success")
    return redirect(url_for("admin.user_management"))


@admin.post("/users/<user_id>/status")
@roles("admin")
def update_managed_user_status(user_id):
    user = document("users", user_id) or abort(404)
    action = request.form.get("action")
    if action not in ("deactivate", "reactivate"):
        abort(400)
    activating = action == "reactivate"
    if str(user_id) == str(current_user.id) and not activating:
        flash("You can’t remove access from your own admin account here.", "error")
        return redirect(url_for("admin.user_management"))
    if not activating and user.get("role") == "admin" and user.get("active", True):
        active_admins = [row for row in query("users", "role", "admin", limit=500) if row.get("active", True)]
        if len(active_admins) <= 1:
            flash("The last active admin account can’t be deactivated.", "error")
            return redirect(url_for("admin.user_management"))
    user["active"] = activating
    if not activating:
        user["session_version"] = int(user.get("session_version", 0)) + 1
    put("users", user_id, {key:value for key,value in user.items() if key != "id" and key != "restaurant"})
    if user.get("role") == "restaurant":
        for place in query("restaurants", "owner_id", str(user_id), limit=100):
            place["account_status"] = "active" if activating else "inactive"
            if not activating:
                place["is_open"] = False
            put("restaurants", place["id"], {key:value for key,value in place.items() if key != "id"})
    add("audit_logs", {"actor_id":str(current_user.id), "action":f"admin_user_{action}", "target":str(user_id), "status":user.get("role"), "created_at":now_iso()})
    flash(f"{user.get('role', 'User').capitalize()} account {('reactivated' if activating else 'deactivated')}.", "success")
    return redirect(url_for("admin.user_management"))


@admin.post("/restaurants/<restaurant_id>/verify")
@roles("admin")
def verify_restaurant(restaurant_id):
    place = document("restaurants", restaurant_id) or abort(404)
    place["verified"] = True
    place["application_status"] = "approved"
    put("restaurants", restaurant_id, {key:value for key,value in dict.items(place) if key != "id"})
    owner = document("users", place["owner_id"])
    if owner:
        owner["verified"] = True
        put("users", place["owner_id"], {key:value for key,value in owner.items() if key != "id"})
    add("audit_logs", {"actor_id":str(current_user.id), "action":"verify_restaurant", "target":restaurant_id, "created_at":now_iso()})
    flash("Restaurant verified.", "success")
    return redirect(url_for("admin.applications"))


@admin.post("/restaurants/<restaurant_id>/reject")
@roles("admin")
def reject_restaurant(restaurant_id):
    place = document("restaurants", restaurant_id) or abort(404)
    if place.get("verified"):
        abort(409)
    place["application_status"] = "rejected"
    put("restaurants", restaurant_id, {key:value for key,value in dict.items(place) if key != "id"})
    notify(place.get("owner_id"), "application", "Restaurant application update", "Your restaurant application was not approved. Contact support if you need help.")
    add("audit_logs", {"actor_id":str(current_user.id), "action":"reject_restaurant", "target":restaurant_id, "created_at":now_iso()})
    flash("Restaurant application declined.", "success")
    return redirect(url_for("admin.applications"))


@admin.post("/delivery-partners/<user_id>/verify")
@roles("admin")
def verify_delivery_partner(user_id):
    user = document("users", user_id) or abort(404)
    if user.get("role") != "delivery":
        abort(400)
    user["verified"] = True
    user["verification_status"] = "verified"
    put("users", user_id, {key:value for key,value in user.items() if key != "id"})
    add("audit_logs", {"actor_id":str(current_user.id), "action":"verify_delivery_partner", "target":user_id, "created_at":now_iso()})
    flash("Delivery partner verified.", "success")
    return redirect(url_for("admin.applications"))


@admin.post("/delivery-partners/<user_id>/reject")
@roles("admin")
def reject_delivery_partner(user_id):
    user = document("users", user_id) or abort(404)
    if user.get("role") != "delivery":
        abort(400)
    if user.get("verified"):
        abort(409)
    user["verification_status"] = "rejected"
    put("users", user_id, {key:value for key,value in user.items() if key != "id"})
    notify(user_id, "application", "Delivery application update", "Your delivery partner application was not approved. Contact support if you need help.")
    add("audit_logs", {"actor_id":str(current_user.id), "action":"reject_delivery_partner", "target":user_id, "created_at":now_iso()})
    flash("Delivery partner application declined.", "success")
    return redirect(url_for("admin.applications"))


@admin.post("/refunds/<refund_id>/review")
@roles("admin")
def review_refund(refund_id):
    refund = document("refunds", refund_id) or abort(404)
    if refund.get("status") != "requested":
        abort(400)
    order = document("orders", refund["order_id"]) or abort(404)
    decision = request.form.get("decision")
    if decision == "approve":
        if order.get("payment_provider") != "development_mock":
            abort(409, "A real refund requires the configured payment provider.")
        refund["status"] = "approved_mock"
        order["payment_status"] = "refunded_mock"
        order["refund_status"] = "approved_mock"
        ledger = document("financial_ledger", order["id"])
        if ledger:
            ledger["status"] = "simulated_refund"
            put("financial_ledger", order["id"], {key:value for key,value in ledger.items() if key != "id"})
    elif decision == "reject":
        refund["status"] = "rejected"
        order["refund_status"] = "rejected"
    else:
        abort(400)
    refund["reviewed_by"] = str(current_user.id)
    refund["reviewed_at"] = now_iso()
    put("refunds", refund_id, {key:value for key,value in refund.items() if key != "id"})
    put("orders", order["id"], {key:value for key,value in order.items() if key != "id"})
    notify(refund.get("customer_id"), "refund", "Refund request reviewed", f"Your request for order #{refund['order_id']} is {refund['status'].replace('_', ' ')}.")
    add("audit_logs", {"actor_id":str(current_user.id), "action":"review_refund", "target":refund_id, "decision":decision, "created_at":now_iso()})
    flash("Refund request reviewed. No real funds were moved.", "success")
    return redirect(url_for("admin.refunds_console"))


@admin.post("/coupons")
@roles("admin")
def create_coupon():
    code = re.sub(r"[^A-Z0-9_-]", "", request.form.get("code", "").upper())[:24]
    kind = request.form.get("discount_type", "fixed")
    try:
        value = int(request.form.get("value", "0"))
        minimum = int(request.form.get("minimum_subtotal", "0"))
        limit = int(request.form.get("usage_limit", "100"))
    except ValueError:
        value, minimum, limit = 0, 0, 0
    if len(code) < 3 or kind not in ("fixed", "percent") or value < 1 or (kind == "percent" and value > 100) or minimum < 0 or limit < 1:
        flash("Check the coupon code, discount and usage limit.", "error")
    elif query("coupons", "code", code, limit=1):
        flash("That coupon code already exists.", "error")
    else:
        add("coupons", {"code":code, "discount_type":kind, "value":value if kind == "percent" else value * 100, "minimum_subtotal":minimum * 100, "usage_limit":limit, "used_by":[], "active":True, "created_at":now_iso()})
        flash("Coupon created.", "success")
    return redirect(url_for("admin.catalog"))


@admin.post("/plans")
@roles("admin")
def create_plan():
    name = request.form.get("name", "").strip()[:80]
    audience = request.form.get("audience", "restaurant")
    try:
        price = int(request.form.get("monthly_price", "0")) * 100
        trial_days = max(0, min(90, int(request.form.get("trial_days", "0"))))
        credit = max(0, int(request.form.get("delivery_credit", "0"))) * 100
        credit_limit = max(0, min(30, int(request.form.get("credit_order_limit", "0"))))
    except ValueError:
        price, trial_days, credit, credit_limit = 0, 0, 0, 0
    if len(name) < 3 or audience not in ("restaurant", "customer") or price < 0:
        flash("Enter a plan name, audience and valid monthly price.", "error")
    elif any(p.get("name", "").casefold() == name.casefold() for p in query("subscription_plans", limit=200)):
        flash("A plan with that name already exists.", "error")
    else:
        add("subscription_plans", {"name":name, "audience":audience, "monthly_price":price, "trial_days":trial_days, "delivery_credit_per_order":credit, "credit_order_limit":credit_limit, "active":True, "created_at":now_iso()})
        flash("Plan created.", "success")
    return redirect(url_for("admin.catalog"))


@admin.post("/plans/<plan_id>/toggle")
@roles("admin")
def toggle_plan(plan_id):
    plan = document("subscription_plans", plan_id) or abort(404)
    plan["active"] = not plan.get("active", True)
    put("subscription_plans", plan_id, {key:value for key,value in plan.items() if key != "id"})
    flash("Plan visibility updated.", "success")
    return redirect(url_for("admin.catalog"))


@admin.post("/coupons/<coupon_id>/toggle")
@roles("admin")
def toggle_coupon(coupon_id):
    coupon = document("coupons", coupon_id) or abort(404)
    coupon["active"] = not coupon.get("active", True)
    put("coupons", coupon_id, {key:value for key,value in coupon.items() if key != "id"})
    add("audit_logs", {"actor_id":str(current_user.id), "action":"toggle_coupon", "target":coupon_id, "active":coupon["active"], "created_at":now_iso()})
    flash("Coupon visibility updated.", "success")
    return redirect(url_for("admin.catalog"))


@admin.post("/contact/<message_id>/resolve")
@roles("admin")
def resolve_contact(message_id):
    message = document("contact_messages", message_id) or abort(404)
    message["status"] = "resolved"
    message["resolved_at"] = now_iso()
    put("contact_messages", message_id, {key:value for key,value in message.items() if key != "id"})
    add("audit_logs", {"actor_id":str(current_user.id), "action":"resolve_contact", "target":message_id, "created_at":now_iso()})
    return redirect(url_for("admin.inbox"))


@delivery.get("/")
@login_required
def delivery_dashboard():
    if current_user.role != "delivery":
        return render_template("delivery_access.html", role=current_user.role)
    if not current_user.verified:
        user = document("users", current_user.id) or {}
        return render_template(
            "delivery_dashboard.html", verified=False, application_status=user.get("verification_status", "pending"),
            jobs=[], map_jobs=[], completed_jobs=[], completed_count=0, active_count=0, available_count=0,
            tile_url=current_app.config.get("OSM_TILE_URL"),
        )
    jobs = query("delivery_jobs", limit=200)
    for job in jobs:
        job["order"] = document("orders", job["order_id"]) or {}
        job["restaurant"] = document("restaurants", job.get("restaurant_id", "")) or {}
        if job["restaurant"].get("location"):
            job["pickup_location"] = job["restaurant"].get("location")
        if job["order"].get("delivery_location"):
            job["destination_location"] = job["order"].get("delivery_location")
    jobs = [job for job in jobs if job.get("status") not in ("delivered", "cancelled") and (
        job.get("partner_id") == str(current_user.id) or
        (job.get("partner_id") is None and job.get("status") == "unassigned" and job["order"].get("status") == "ready")
    )]
    completed = query("delivery_jobs", "partner_id", str(current_user.id), limit=200)
    completed_jobs = sorted(
        [job for job in completed if job.get("status") == "delivered"],
        key=lambda row: str(row.get("updated_at", row.get("created_at", ""))), reverse=True,
    )[:10]
    map_jobs = [{
        "id": job["id"], "status": job.get("status"),
        "partner_id": job.get("partner_id"),
        "public_id": job["order"].get("public_id", job["id"]),
        "delivery_cost": job.get("delivery_cost", 0),
        "pickup": job["restaurant"].get("location") or job.get("pickup_location"), "dropoff": job.get("destination_location"),
        "pickup_address": job["restaurant"].get("address") or job["restaurant"].get("area", "Pickup location"),
        "dropoff_address": job["order"].get("address", "Customer delivery point"),
        "live": fresh_live_location(job), "pickup_name": job["restaurant"].get("name", job.get("restaurant_id", "Restaurant")),
        "dropoff_name": job["order"].get("address", "Customer delivery point"),
    } for job in jobs]
    return render_template(
        "delivery_dashboard.html", verified=True, application_status="verified", jobs=jobs,
        map_jobs=map_jobs, completed_jobs=completed_jobs,
        completed_count=sum(1 for job in completed if job.get("status") == "delivered"),
        active_count=sum(1 for job in jobs if job.get("partner_id") == str(current_user.id)),
        available_count=sum(1 for job in jobs if job.get("partner_id") is None),
        tile_url=current_app.config.get("OSM_TILE_URL"),
    )


@delivery.post("/jobs/<job_id>/<action>")
@roles("delivery")
def delivery_action(job_id, action):
    if not current_user.verified:
        abort(403)
    client = get_db()
    job_ref = client.collection("delivery_jobs").document(job_id)
    new_status = None
    order_id = None
    customer_id = None

    def update(transaction):
        nonlocal new_status, order_id, customer_id
        new_status = None
        order_id = None
        customer_id = None
        snap = job_ref.get(transaction=transaction)
        if not snap.exists:
            return
        job = snap.to_dict()
        order_id = job.get("order_id", "")
        order_ref = client.collection("orders").document(order_id)
        order_snap = order_ref.get(transaction=transaction)
        order_data = order_snap.to_dict() if order_snap.exists else {}
        customer_id = order_data.get("customer_id")
        if action == "claim" and order_data.get("status") == "ready" and job.get("partner_id") is None and job.get("status") == "unassigned":
            new_status = "assigned"
            assigned_at = now_iso()
            transaction.update(job_ref, {"partner_id":str(current_user.id), "status":new_status, "updated_at":assigned_at})
            history = order_data.get("status_history", [])
            history.append({"status":"delivery_assigned", "created_at":assigned_at})
            transaction.update(order_ref, {"status_history":history})
        elif job.get("partner_id") == str(current_user.id) and action in ("picked-up", "delivered"):
            expected = {"picked-up":"assigned", "delivered":"picked_up"}[action]
            if job.get("status") == expected:
                new_status = "picked_up" if action == "picked-up" else "delivered"
                transaction.update(job_ref, {"status":new_status, "updated_at":now_iso(), **({"live_location":None, "location_sharing":False} if new_status == "delivered" else {})})
                order_status = "picked_up" if action == "picked-up" else "delivered"
                history = order_data.get("status_history", [])
                history.append({"status":order_status, "created_at":now_iso()})
                transaction.update(order_ref, {"status":order_status, "status_history":history})

    transaction = client.transaction()
    if callable(transaction):
        # Keep lightweight transaction adapters usable in unit tests.
        transaction(update)
    else:
        from google.cloud import firestore
        firestore.transactional(update)(transaction)
    if not new_status:
        abort(400)
    notify(customer_id, "order", "Delivery update", f"Your order was marked {new_status.replace('_', ' ')}.", url_for("customer.order_detail", order_id=order_id))
    return redirect(url_for("delivery.delivery_dashboard"))


@delivery.get("/jobs/<job_id>/map-data")
@roles("delivery")
def delivery_map_data(job_id):
    if not current_user.verified:
        abort(403)
    job = document("delivery_jobs", job_id) or abort(404)
    order = document("orders", job.get("order_id", "")) or {}
    owns_job = job.get("partner_id") == str(current_user.id)
    can_preview = job.get("partner_id") is None and order.get("status") == "ready" and job.get("status") == "unassigned"
    if not owns_job and not can_preview:
        abort(403)
    restaurant = document("restaurants", job.get("restaurant_id", "")) or {}
    return jsonify({
        "id": job_id,
        "status": job.get("status"),
        "pickup": restaurant.get("location") or job.get("pickup_location"),
        "dropoff": order.get("delivery_location") or job.get("destination_location"),
        "pickup_name": restaurant.get("name", order.get("restaurant_name", "Restaurant")),
        "pickup_address": restaurant.get("address") or restaurant.get("area", "Pickup location"),
        "dropoff_name": order.get("address", "Customer delivery point"),
        "live": fresh_live_location(job),
        "updated_at": job.get("updated_at"),
    })


@delivery.get("/jobs/board-data")
@roles("delivery")
def delivery_board_data():
    if not current_user.verified:
        abort(403)
    rows = []
    for job in query("delivery_jobs", limit=300):
        if job.get("status") in ("delivered", "cancelled"):
            continue
        order = document("orders", job.get("order_id", "")) or {}
        mine = job.get("partner_id") == str(current_user.id)
        available = job.get("partner_id") is None and job.get("status") == "unassigned" and order.get("status") == "ready"
        if not mine and not available:
            continue
        restaurant = document("restaurants", job.get("restaurant_id", "")) or {}
        rows.append({
            "id": job["id"], "status": job.get("status"), "partner_id": job.get("partner_id"),
            "public_id": order.get("public_id", job.get("order_id", "")),
            "restaurant_id": job.get("restaurant_id"),
            "pickup": restaurant.get("location") or job.get("pickup_location"),
            "dropoff": order.get("delivery_location") or job.get("destination_location"),
            "pickup_name": restaurant.get("name", order.get("restaurant_name", "Restaurant")),
            "pickup_address": restaurant.get("address") or restaurant.get("area", "Pickup location"),
            "dropoff_name": order.get("address", "Customer delivery point"),
            "dropoff_address": order.get("address", "Customer delivery point"),
            "live": fresh_live_location(job),
            "delivery_cost": job.get("delivery_cost", 0),
        })
    return jsonify({"jobs": rows, "updated_at": now_iso()})


@delivery.post("/jobs/<job_id>/location")
@limiter.limit("30 per minute")
@roles("delivery")
def delivery_location(job_id):
    if not current_user.verified:
        abort(403)
    job = document("delivery_jobs", job_id) or abort(404)
    if job.get("partner_id") != str(current_user.id) or job.get("status") not in ("assigned", "picked_up"):
        abort(403)
    if request.form.get("stop") == "1":
        job["live_location"] = None
        job["location_sharing"] = False
        put("delivery_jobs", job_id, {key:value for key,value in job.items() if key != "id"})
        return jsonify({"saved": True, "sharing": False})
    point = coordinates(
        request.form.get("latitude"), request.form.get("longitude"), request.form.get("accuracy"),
    )
    if not point:
        return jsonify({"error": "A valid GPS position is required."}), 400
    point["updated_at"] = now_iso()
    job["live_location"] = point
    job["updated_at"] = point["updated_at"]
    job["location_sharing"] = True
    put("delivery_jobs", job_id, {key:value for key,value in job.items() if key != "id"})
    return jsonify({"saved": True, "updated_at": point["updated_at"]})
