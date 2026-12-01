"""Firestore-only persistence layer for Dine Direct.

The Admin SDK uses Application Default Credentials or the service account JSON
path supplied through FIREBASE_CREDENTIALS. Credentials are never committed.
"""
import os
import json
from pathlib import Path
from datetime import datetime, timezone
from threading import Lock

_lock = Lock()
_client = None
_initialization_error = None


class FirestoreUnavailable(RuntimeError):
    """A Firestore RPC failed after the Admin client was initialized."""

    def __init__(self, operation, cause):
        super().__init__(f"Firestore {operation} failed")
        self.operation = operation
        self.__cause__ = cause


def _rpc_timeout():
    try:
        return max(1.0, min(60.0, float(os.getenv("FIRESTORE_RPC_TIMEOUT", "15"))))
    except (TypeError, ValueError):
        return 15.0


def _rpc_retry(timeout):
    from google.api_core.retry import Retry
    return Retry(deadline=timeout)


class DotDict(dict):
    """Firestore document with safe attribute-style template access."""
    def __getattribute__(self, key):
        if not key.startswith("_") and key in self:
            return dict.__getitem__(self, key)
        return dict.__getattribute__(self, key)


def wrap(value):
    if isinstance(value, dict):
        converted = {}
        for key, item in value.items():
            if key.endswith("_at") and isinstance(item, str):
                try:
                    item = datetime.fromisoformat(item)
                except ValueError:
                    pass
            converted[key] = wrap(item)
        return DotDict(converted)
    if isinstance(value, list):
        return [wrap(v) for v in value]
    return value


def plain(value):
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value


def get_db():
    global _client, _initialization_error
    if _client is not None:
        return _client
    if _initialization_error:
        return None
    with _lock:
        if _client is not None:
            return _client
        try:
            import firebase_admin
            from firebase_admin import credentials, firestore
            if not firebase_admin._apps:
                credential_json = os.getenv("FIREBASE_CREDENTIALS_JSON")
                credential_path = os.getenv("FIREBASE_CREDENTIALS")
                if credential_json:
                    cred = credentials.Certificate(json.loads(credential_json))
                elif credential_path and not os.path.isabs(credential_path):
                    project_relative_path = Path(__file__).resolve().parent.parent / credential_path
                    if project_relative_path.exists():
                        credential_path = str(project_relative_path)
                    cred = credentials.Certificate(credential_path)
                else:
                    cred = credentials.Certificate(credential_path) if credential_path else credentials.ApplicationDefault()
                options = {"projectId": os.getenv("FIREBASE_PROJECT_ID")} if os.getenv("FIREBASE_PROJECT_ID") else None
                firebase_admin.initialize_app(cred, options)
            _client = firestore.client()
        except Exception as exc:  # surfaced on screens and CLI without leaking credentials
            _initialization_error = exc
            return None
    return _client


def setup_error():
    if _initialization_error:
        return "Firestore is not connected. Check Firebase Admin setup and server credentials."
    return None


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def document(collection, doc_id):
    client = get_db()
    if not client:
        return None
    timeout = _rpc_timeout()
    try:
        snap = client.collection(collection).document(str(doc_id)).get(
            timeout=timeout, retry=_rpc_retry(timeout)
        )
    except Exception as exc:
        raise FirestoreUnavailable(f"read {collection}/{doc_id}", exc) from exc
    if not snap.exists:
        return None
    value = snap.to_dict() or {}
    value["id"] = snap.id
    return wrap(value)


def query(collection, field=None, equals=None, order_by=None, descending=False, limit=100):
    client = get_db()
    if not client:
        return []
    ref = client.collection(collection)
    if field is not None:
        ref = ref.where(field, "==", equals)
    if order_by:
        from google.cloud.firestore import Query
        ref = ref.order_by(order_by, direction=Query.DESCENDING if descending else Query.ASCENDING)
    try:
        timeout = _rpc_timeout()
        return [wrap(dict(s.to_dict() or {}, id=s.id)) for s in ref.limit(limit).stream(
            timeout=timeout, retry=_rpc_retry(timeout)
        )]
    except Exception as exc:
        # Composite indexes may not have finished deploying in a fresh project.
        # Preserve ordered customer screens by sorting the equality results locally.
        if order_by:
            try:
                from google.api_core.exceptions import FailedPrecondition
            except ImportError:
                FailedPrecondition = ()
            if isinstance(exc, FailedPrecondition):
                try:
                    fallback_ref = client.collection(collection)
                    if field is not None:
                        fallback_ref = fallback_ref.where(field, "==", equals)
                    rows = [wrap(dict(s.to_dict() or {}, id=s.id)) for s in fallback_ref.stream(
                        timeout=timeout, retry=_rpc_retry(timeout)
                    )]
                    rows.sort(key=lambda row: str(row.get(order_by, "")), reverse=descending)
                    return rows[:limit]
                except Exception as fallback_exc:
                    raise FirestoreUnavailable(f"query {collection}", fallback_exc) from fallback_exc
        raise FirestoreUnavailable(f"query {collection}", exc) from exc


def put(collection, doc_id, data, merge=False):
    client = get_db()
    if not client:
        raise RuntimeError("Firestore is not configured. Add Firebase credentials and FIREBASE_PROJECT_ID.")
    timeout = _rpc_timeout()
    try:
        client.collection(collection).document(str(doc_id)).set(
            plain(data), merge=merge, timeout=timeout, retry=_rpc_retry(timeout)
        )
    except Exception as exc:
        raise FirestoreUnavailable(f"write {collection}/{doc_id}", exc) from exc
    return document(collection, doc_id)


def add(collection, data):
    client = get_db()
    if not client:
        raise RuntimeError("Firestore is not configured. Add Firebase credentials and FIREBASE_PROJECT_ID.")
    ref = client.collection(collection).document()
    timeout = _rpc_timeout()
    try:
        ref.set(plain(data), timeout=timeout, retry=_rpc_retry(timeout))
    except Exception as exc:
        raise FirestoreUnavailable(f"create in {collection}", exc) from exc
    return wrap(dict(data, id=ref.id))


def put_many(documents):
    """Atomically write (collection, id, data) tuples in one Firestore batch."""
    client = get_db()
    if not client:
        raise RuntimeError("Firestore is not configured. Add Firebase credentials and FIREBASE_PROJECT_ID.")
    batch = client.batch()
    for collection, doc_id, data in documents:
        batch.set(client.collection(collection).document(str(doc_id)), plain(data))
    timeout = _rpc_timeout()
    try:
        batch.commit(timeout=timeout, retry=_rpc_retry(timeout))
    except Exception as exc:
        raise FirestoreUnavailable("batch write", exc) from exc


def delete(collection, doc_id):
    client = get_db()
    if client:
        timeout = _rpc_timeout()
        try:
            client.collection(collection).document(str(doc_id)).delete(
                timeout=timeout, retry=_rpc_retry(timeout)
            )
        except Exception as exc:
            raise FirestoreUnavailable(f"delete {collection}/{doc_id}", exc) from exc


def seed():
    """Create plans and idempotent sample kitchens outside production."""
    if not get_db():
        raise RuntimeError(setup_error() or "Firestore is unavailable")
    if not query("subscription_plans", limit=1):
        for plan in [
            {"name": "Starter", "audience": "restaurant", "monthly_price": 99900, "trial_days": 30, "active": True},
            {"name": "Growth", "audience": "restaurant", "monthly_price": 199900, "trial_days": 30, "active": True},
            {"name": "Customer Plus", "audience": "customer", "monthly_price": 14900, "trial_days": 0, "delivery_credit_per_order":2000, "credit_order_limit":5, "active": True},
        ]:
            add("subscription_plans", plan)
    environment = (os.getenv("APP_ENV") or os.getenv("FLASK_ENV") or "").lower()
    if environment != "production":
        from werkzeug.security import generate_password_hash

        owners = query("users", "email", "kitchen@example.test", limit=1)
        if owners:
            owner_id = owners[0]["id"]
        else:
            owner_id = "demo-owner-kitchen"
            put("users", owner_id, {
                "name": "Sample Kitchen", "email": "kitchen@example.test",
                "password_hash": generate_password_hash("sample-password"),
                "role": "restaurant", "active": True, "verified": True,
                "session_version": 0, "created_at": now_iso(), "sample": True,
            })

        def photo(photo_id, width=900):
            return f"https://images.unsplash.com/{photo_id}?auto=format&fit=crop&w={width}&q=82"

        demo_restaurants = [
            {
                "id": "demo-deccan-table", "name": "Deccan Table", "slug": "deccan-table",
                "description": "Hyderabadi comfort food, made with care.", "cuisine": "Hyderabadi",
                "area": "Banjara Hills", "address": "Road No. 12, Banjara Hills, Hyderabad, Telangana",
                "location": {"lat": 17.4126, "lng": 78.4482}, "image_url": photo("photo-1563379091339-03246963d51a"),
                "items": [
                    ("demo-biryani", "Dum Vegetable Biryani", "Fragrant rice, vegetables and warming spices.", "Mains", 22000, True, "photo-1563379091339-03246963d51a"),
                    ("demo-wrap", "Paneer Tikka Wrap", "Smoky paneer with fresh chutney.", "Quick bites", 18000, True, "photo-1701579231378-3726490a407b"),
                    ("demo-dessert", "Double Ka Meetha", "A classic celebratory dessert.", "Dessert", 11000, True, "photo-1563805042-7684c019e1cb"),
                    ("demo-haleem", "Slow-Cooked Haleem", "A rich, slow-cooked Hyderabad favourite.", "Mains", 26000, False, "photo-1603894584373-5ac82b2ae398"),
                ],
            },
            {
                "id": "demo-niloufer-tiffins", "name": "Niloufer Tiffins", "slug": "niloufer-tiffins",
                "description": "Crisp dosas and comforting breakfast classics.", "cuisine": "South Indian",
                "area": "Jubilee Hills", "address": "Jubilee Hills Road No. 36, Hyderabad, Telangana",
                "location": {"lat": 17.4318, "lng": 78.4073}, "image_url": photo("photo-1743517894265-c86ab035adef"),
                "items": [
                    ("demo-masala-dosa", "Masala Dosa", "Golden dosa with potato masala and chutneys.", "Breakfast", 16000, True, "photo-1743517894265-c86ab035adef"),
                    ("demo-idli", "Soft Idli Plate", "Steamed idlis with sambar and coconut chutney.", "Breakfast", 9000, True, "photo-1546833999-b9f581a1996d"),
                    ("demo-ghee-podi", "Ghee Podi Idli", "Bite-sized idlis tossed in podi and ghee.", "Quick bites", 12000, True, "photo-1565557623262-b51c2513a641"),
                    ("demo-filter-coffee", "Filter Coffee", "Strong South Indian filter coffee.", "Drinks", 6000, True, "photo-1509042239860-f550ce710b93"),
                ],
            },
            {
                "id": "demo-spice-route", "name": "Spice Route Kitchen", "slug": "spice-route-kitchen",
                "description": "North Indian favourites, made fresh to order.", "cuisine": "North Indian",
                "area": "Madhapur", "address": "Hitech City Road, Madhapur, Hyderabad, Telangana",
                "location": {"lat": 17.4485, "lng": 78.3908}, "image_url": photo("photo-1701579231378-3726490a407b"),
                "items": [
                    ("demo-paneer-butter", "Paneer Butter Masala", "Creamy tomato curry with soft paneer.", "Mains", 24000, True, "photo-1701579231378-3726490a407b"),
                    ("demo-dal-makhani", "Dal Makhani", "Slow-simmered black lentils with a little cream.", "Mains", 19000, True, "photo-1603894584373-5ac82b2ae398"),
                    ("demo-naan", "Butter Naan", "Soft naan finished with butter.", "Breads", 5000, True, "photo-1546833999-b9f581a1996d"),
                    ("demo-lassi", "Mango Lassi", "Chilled yogurt blended with mango.", "Drinks", 10000, True, "photo-1513558161293-cdaf765edfd7"),
                ],
            },
            {
                "id": "demo-coastal-spice", "name": "Coastal Spice House", "slug": "coastal-spice-house",
                "description": "Coastal curries, bright flavours and fresh herbs.", "cuisine": "Coastal Indian",
                "area": "Gachibowli", "address": "Gachibowli Main Road, Hyderabad, Telangana",
                "location": {"lat": 17.4401, "lng": 78.3489}, "image_url": photo("photo-1603894584373-5ac82b2ae398"),
                "items": [
                    ("demo-fish-curry", "Andhra Fish Curry", "Tangy tamarind curry with fresh fish.", "Mains", 28000, False, "photo-1603894584373-5ac82b2ae398"),
                    ("demo-prawn-fry", "Pepper Prawn Fry", "Prawns tossed with pepper and curry leaves.", "Mains", 32000, False, "photo-1555939594-58d7cb561ad1"),
                    ("demo-lemon-rice", "Lemon Rice", "Tempered rice with lemon, peanuts and curry leaves.", "Mains", 14000, True, "photo-1546833999-b9f581a1996d"),
                    ("demo-coconut-pudding", "Tender Coconut Pudding", "A cool, delicate coconut dessert.", "Dessert", 10000, True, "photo-1563805042-7684c019e1cb"),
                ],
            },
            {
                "id": "demo-green-bowl", "name": "Green Bowl Hyderabad", "slug": "green-bowl-hyderabad",
                "description": "Fresh, colourful bowls for an easy everyday meal.", "cuisine": "Healthy bowls",
                "area": "Kondapur", "address": "Kondapur Main Road, Hyderabad, Telangana",
                "location": {"lat": 17.4619, "lng": 78.3632}, "image_url": photo("photo-1540189549336-e6e99c3679fe"),
                "items": [
                    ("demo-grain-bowl", "Roasted Veg Grain Bowl", "Seasonal vegetables, grains and lemon dressing.", "Bowls", 21000, True, "photo-1540189549336-e6e99c3679fe"),
                    ("demo-chickpea-salad", "Chickpea Garden Salad", "Chickpeas, greens, cucumber and herbs.", "Salads", 17000, True, "photo-1512621776951-a57141f2eefd"),
                    ("demo-paneer-bowl", "Tandoori Paneer Bowl", "Tandoori paneer with greens and mint yogurt.", "Bowls", 23000, True, "photo-1701579231378-3726490a407b"),
                    ("demo-fruit-cup", "Seasonal Fruit Cup", "Fresh cut fruit, prepared each morning.", "Sides", 9000, True, "photo-1490474418585-ba9bad8fd0ea"),
                ],
            },
        ]

        for demo in demo_restaurants:
            existing = query("restaurants", "slug", demo["slug"], limit=1)
            items = [
                {"id": item_id, "name": name, "description": description,
                 "category": category, "price": price, "available": True,
                 "vegetarian": vegetarian, "image_url": photo(image_id, 700)}
                for item_id, name, description, category, price, vegetarian, image_id in demo["items"]
            ]
            if existing:
                place = existing[0]
                if place.get("sample"):
                    changed = False
                    for key in ("address", "location"):
                        if place.get(key) != demo.get(key):
                            place[key] = demo[key]
                            changed = True
                    if not place.get("image_url"):
                        place["image_url"] = demo["image_url"]
                        changed = True
                    image_by_id = {item["id"]: item["image_url"] for item in items}
                    for item in place.get("items", []):
                        if not item.get("image_url") and item.get("id") in image_by_id:
                            item["image_url"] = image_by_id[item["id"]]
                            changed = True
                    if changed:
                        put("restaurants", place["id"], {k: v for k, v in dict.items(place) if k != "id"})
                continue
            put("restaurants", demo["id"], {
                "owner_id": owner_id, "name": demo["name"], "slug": demo["slug"],
                "description": demo["description"], "cuisine": demo["cuisine"],
                "area": demo["area"], "address": demo["address"], "location": demo["location"],
                "image_url": demo["image_url"],
                "verified": True, "is_open": True, "packaging_fee": 0,
                "sample": True, "created_at": now_iso(), "items": items,
            })

        def sample_account(doc_id, email, name, role, verified):
            found = query("users", "email", email, limit=1)
            if found:
                return found[0]["id"]
            if document("users", doc_id):
                return doc_id
            put("users", doc_id, {
                "name": name, "email": email,
                "password_hash": generate_password_hash("sample-password"),
                "role": role, "active": True, "verified": verified,
                "verification_status": "approved" if verified else "pending",
                "session_version": 0, "created_at": now_iso(), "sample": True,
                **({"favorites": [], "saved_addresses": []} if role == "customer" else {}),
            })
            return doc_id

        customer_id = sample_account("demo-customer", "demo-customer@example.test", "Demo Customer", "customer", True)
        delivery_partner_id = sample_account("demo-delivery-partner", "demo-delivery@example.test", "Demo Delivery Partner", "delivery", True)
        demo_order_specs = [
            {"id":"demo-order-preparing", "public_id":"DEMO-PREP-001", "status":"preparing", "delivery_location":{"lat":17.4198,"lng":78.4381}, "address":"Plot 18, Road No. 10, Banjara Hills, Hyderabad", "history":["placed","accepted","preparing"]},
            {"id":"demo-order-ready", "public_id":"DEMO-READY-001", "status":"ready", "delivery_location":{"lat":17.4058,"lng":78.4394}, "address":"Flat 302, Road No. 5, Banjara Hills, Hyderabad", "history":["placed","accepted","preparing","ready"]},
        ]
        for demo_order in demo_order_specs:
            order_time = now_iso()
            unit_price = 22000
            subtotal = unit_price
            tax = subtotal // 20
            delivery_charge = 4000
            order = {
                "public_id": demo_order["public_id"], "customer_id": str(customer_id),
                "customer_name": "Demo Customer", "restaurant_id": "demo-deccan-table",
                "restaurant_name": "Deccan Table", "status": demo_order["status"],
                "status_history":[{"status":status,"created_at":order_time} for status in demo_order["history"]],
                "payment_status":"simulated", "payment_provider":"development_mock",
                "address":demo_order["address"], "delivery_location":demo_order["delivery_location"],
                "delivery_method":"Platform-arranged delivery",
                "lines":[{"item_id":"demo-biryani","item_name":"Dum Vegetable Biryani","unit_price":unit_price,"quantity":1}],
                "food_subtotal":subtotal, "tax_amount":tax, "packaging_fee":0, "platform_fee":0,
                "delivery_fee_customer":delivery_charge, "delivery_fee_listed":6000,
                "customer_credit":0, "coupon_discount":0, "delivery_actual_cost":6000,
                "delivery_cost_payer":"platform", "total":subtotal+tax+delivery_charge,
                "created_at":order_time, "sample":True,
            }
            put("orders", demo_order["id"], order)
            put("delivery_jobs", f"{demo_order['id']}-job", {
                "order_id":demo_order["id"], "partner_id":None, "status":"unassigned",
                "delivery_cost":6000, "restaurant_id":"demo-deccan-table",
                "pickup_location":{"lat":17.4126,"lng":78.4482},
                "destination_location":demo_order["delivery_location"],
                "created_at":order_time, "sample":True,
            })
    if not query("coupons", limit=1):
        add("coupons", {"code":"WELCOME10", "discount_type":"percent", "value":10, "minimum_subtotal":10000, "usage_limit":1000, "used_by":[], "active":True, "created_at":now_iso(), "sample":True})
