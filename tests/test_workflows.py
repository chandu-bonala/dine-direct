from io import BytesIO
from pathlib import Path


def test_customer_can_open_restaurant_and_add_menu_item(client, login_as):
    login_as("customer-1")
    response = client.get("/restaurants/test-kitchen")
    assert response.status_code == 200
    assert b"Test Kitchen" in response.data
    response = client.post("/customer/cart/add/item-1")
    assert response.status_code == 302
    response = client.get("/customer/cart")
    assert response.status_code == 200
    assert b"Rice Bowl" in response.data


def test_customer_menu_offers_order_and_cart_without_redirect(client, login_as):
    login_as("customer-1")
    page = client.get("/restaurants/test-kitchen")
    assert page.status_code == 200
    assert b"Order now" in page.data
    assert b"Add to cart" in page.data

    response = client.post(
        "/customer/cart/add/item-1", data={"quantity": "2"},
        headers={"Accept": "application/json"},
    )
    assert response.status_code == 200
    assert response.json["cart_count"] == 2


def test_genie_conversation_adds_available_menu_item_to_customer_bag(client, login_as):
    login_as("customer-1")
    response = client.post("/customer/genie/search", json={"message": "Add one Rice Bowl to my bag"})
    assert response.status_code == 200
    assert response.json["intent"] == "add"
    assert response.json["results"][0]["name"] == "Rice Bowl"
    assert "added" in response.json["message"].casefold()
    with client.session_transaction() as session:
        assert session["cart"] == {"item-1": 1}


def test_genie_combo_asks_for_budget_before_building(client, login_as):
    login_as("customer-1")
    response = client.post("/customer/genie/search", json={"message": "Build me a meal combo"})
    assert response.status_code == 200
    assert response.json["intent"] == "combo"
    assert response.json["results"] == []
    assert "budget" in response.json["message"].casefold()


def test_genie_vegetarian_request_uses_menu_metadata(client, login_as):
    login_as("customer-1")
    response = client.post("/customer/genie/search", json={"message": "Need a vegetarian?"})
    assert response.status_code == 200
    assert [row["name"] for row in response.json["results"]] == ["Rice Bowl"]


def test_customer_can_replace_mixed_restaurant_cart(client, login_as, app):
    login_as("customer-1")
    app.test_store["restaurants"]["restaurant-2"] = {
        "id": "restaurant-2", "owner_id": "restaurant-2", "name": "Second Kitchen",
        "slug": "second-kitchen", "verified": True, "is_open": True,
        "packaging_fee": 0, "items": [{
            "id": "item-2", "name": "Second bowl", "price": 8000, "available": True,
        }],
    }
    first = client.post(
        "/customer/cart/add/item-1", data={"quantity": "1"},
        headers={"Accept": "application/json"},
    )
    assert first.status_code == 200

    conflict = client.post(
        "/customer/cart/add/item-2", data={"quantity": "1"},
        headers={"Accept": "application/json"},
    )
    assert conflict.status_code == 409
    assert conflict.json["requires_replace"] is True

    replaced = client.post(
        "/customer/cart/add/item-2", data={"quantity": "1", "replace_cart": "true"},
        headers={"Accept": "application/json"},
    )
    assert replaced.status_code == 200
    with client.session_transaction() as session:
        assert session["cart"] == {"item-2": 1}


def test_customer_can_complete_mock_checkout_and_view_order(client, login_as):
    login_as("customer-1")
    assert client.get("/").status_code == 200
    assert client.get("/restaurants").status_code == 200
    assert client.get("/restaurants/test-kitchen").status_code == 200

    added = client.post(
        "/customer/cart/add/item-1", data={"quantity": "2"},
        headers={"Accept": "application/json"},
    )
    assert added.status_code == 200
    assert client.get("/customer/cart").status_code == 200
    checkout = client.get("/customer/checkout")
    assert checkout.status_code == 200
    assert b"Rice Bowl" in checkout.data

    placed = client.post("/customer/checkout", data={
        "address": "123 Test Street, Hyderabad", "delivery_method": "Platform-arranged delivery",
        "delivery_latitude": "17.385", "delivery_longitude": "78.4867", "delivery_accuracy": "12.5",
    })
    assert placed.status_code == 302
    order_location = placed.headers["Location"]
    order_id = order_location.rstrip("/").split("/")[-1]
    order = client.application.test_store["orders"][order_id]
    assert order["delivery_location"] == {"lat": 17.385, "lng": 78.4867, "accuracy_m": 12.5}
    job = next(iter(client.application.test_store["delivery_jobs"].values()))
    assert job["destination_location"] == order["delivery_location"]
    detail = client.get(order_location)
    assert detail.status_code == 200
    assert b"Order" in detail.data
    history = client.get("/customer/orders")
    assert history.status_code == 200
    assert order_id.encode() in history.data
    with client.session_transaction() as session:
        assert session.get("cart", {}) == {}


def test_restaurant_detail_handles_legacy_records_without_optional_fields(client, app):
    place = app.test_store["restaurants"]["restaurant-1"]
    place.pop("packaging_fee")
    place.pop("items")

    response = client.get("/restaurants/test-kitchen")

    assert response.status_code == 200
    assert b"Test Kitchen" in response.data
    assert b"packaging \xe2\x82\xb90.00" in response.data


def test_restaurant_can_upload_a_menu_photo(client, login_as, app):
    from PIL import Image

    login_as("restaurant-1")
    image = BytesIO()
    Image.new("RGB", (8, 8), "tomato").save(image, format="PNG")
    image.seek(0)
    response = client.post("/restaurant/menu", data={
        "name": "Test special", "price": "12500", "category": "Mains",
        "description": "A test item", "image": (image, "dish.png"),
    })
    assert response.status_code == 302
    item = app.test_store["restaurants"]["restaurant-1"]["items"][-1]
    assert item["image_url"].startswith("/static/uploads/menu/")
    uploaded_path = Path(app.static_folder) / item["image_url"].removeprefix("/static/")
    assert uploaded_path.is_file()
    uploaded_path.unlink()


def test_restaurant_onboarding_requires_and_saves_a_photo(client, app):
    from PIL import Image

    app.test_store["users"]["new-restaurant"] = {
        "id": "new-restaurant", "name": "New Restaurant", "email": "new@example.test",
        "role": "restaurant", "active": True, "verified": True, "session_version": 0,
    }
    with client.session_transaction() as session:
        session["_user_id"] = "new-restaurant|0"
        session["_fresh"] = True

    image = BytesIO()
    Image.new("RGB", (8, 8), "coral").save(image, format="JPEG")
    image.seek(0)
    response = client.post("/restaurant/onboard", data={
        "name": "New Kitchen", "cuisine": "Indian", "area": "Hyderabad",
        "address": "44 New Kitchen Street, Hyderabad",
        "pickup_latitude": "17.385", "pickup_longitude": "78.4867",
        "restaurant_image": (image, "restaurant.jpg"),
    })
    assert response.status_code == 302
    restaurant_doc = next(
        row for row in app.test_store["restaurants"].values()
        if row.get("owner_id") == "new-restaurant"
    )
    assert restaurant_doc["image_url"].startswith("/static/uploads/restaurants/")
    assert restaurant_doc["location"]["lat"] == 17.385
    assert restaurant_doc["address"] == "44 New Kitchen Street, Hyderabad"
    uploaded_path = Path(app.static_folder) / restaurant_doc["image_url"].removeprefix("/static/")
    assert uploaded_path.is_file()
    uploaded_path.unlink()


def test_restaurant_onboarding_rejects_missing_pickup_pin(client, app):
    app.test_store["users"]["new-restaurant"] = {
        "id": "new-restaurant", "name": "New Restaurant", "email": "new@example.test",
        "role": "restaurant", "active": True, "verified": True, "session_version": 0,
    }
    with client.session_transaction() as session:
        session["_user_id"] = "new-restaurant|0"
        session["_fresh"] = True
    response = client.post("/restaurant/onboard", data={
        "name": "No Pin Kitchen", "address": "44 New Kitchen Street, Hyderabad",
    })
    assert response.status_code == 200
    assert b"Set the restaurant pickup pin" in response.data
    assert b"leaflet" not in response.data.lower()
    assert b"pickup-map" not in response.data
    assert b"Pickup latitude" not in response.data
    assert b'name="pickup_latitude" id="pickup-latitude" type="hidden"' in response.data or b'type="hidden" name="pickup_latitude"' in response.data
    assert not any(row.get("owner_id") == "new-restaurant" for row in app.test_store["restaurants"].values())


def test_restaurant_screens_render_for_restaurant_owner(client, login_as):
    login_as("restaurant-1")
    for path in ("/restaurant/", "/restaurant/menu", "/restaurant/subscription"):
        response = client.get(path)
        assert response.status_code == 200, path
        if path == "/restaurant/":
            assert b"Capture live location" in response.data
            assert b"restaurant-pickup-map" not in response.data
            assert b"Leaflet" not in response.data


def test_restaurant_portal_remains_role_protected(client, login_as):
    login_as("customer-1")
    response = client.get("/restaurant/")
    assert response.status_code == 403


def test_customer_checkout_page_renders_from_session_cart(client, login_as):
    login_as("customer-1")
    with client.session_transaction() as session:
        session["cart"] = {"item-1": 1}
    response = client.get("/customer/checkout")
    assert response.status_code == 200
    assert b"Rice Bowl" in response.data


def test_customer_screens_load_through_order_history(client, login_as):
    login_as("customer-1")
    with client.session_transaction() as session:
        session["cart"] = {"item-1": 1}

    for path in (
        "/", "/restaurants", "/restaurants/test-kitchen",
        "/customer/favorites", "/customer/addresses", "/customer/membership",
        "/customer/notifications", "/customer/cart", "/customer/checkout",
        "/customer/orders",
    ):
        response = client.get(path)
        assert response.status_code == 200, f"{path}: {response.status_code}"


def test_admin_and_delivery_dashboards_render(client, login_as):
    login_as("admin-1")
    for path in ("/admin/", "/admin/applications", "/admin/orders", "/admin/analytics",
                 "/admin/refunds", "/admin/catalog", "/admin/inbox", "/admin/audit"):
        response = client.get(path)
        assert response.status_code == 200, f"{path}: {response.status_code} {response.data[:500]!r}"
    login_as("delivery-1")
    delivery_page = client.get("/delivery/")
    assert delivery_page.status_code == 200
    assert b"Navigate to customer" in delivery_page.data
    dialog_start = delivery_page.data.index(b'<dialog id="delivery-map-dialog"')
    dialog_tag = delivery_page.data[dialog_start:delivery_page.data.index(b">", dialog_start) + 1]
    assert b" open" not in dialog_tag
    assert b"delivery-map-dialog:not([open]){display:none!important}" in delivery_page.data


def test_admin_can_approve_and_reject_applications(client, app, login_as):
    store = app.test_store
    store["restaurants"]["awaiting-review"] = {
        "id": "awaiting-review", "owner_id": "restaurant-1", "name": "New Kitchen",
        "verified": False, "application_status": "pending", "items": [],
    }
    store["users"]["delivery-pending"] = {
        "id": "delivery-pending", "name": "New Courier", "email": "courier@example.test",
        "role": "delivery", "active": True, "verified": False, "session_version": 0,
    }
    login_as("admin-1")

    response = client.post("/admin/restaurants/awaiting-review/verify")
    assert response.status_code == 302
    assert store["restaurants"]["awaiting-review"]["application_status"] == "approved"
    assert store["restaurants"]["awaiting-review"]["verified"] is True

    response = client.post("/admin/delivery-partners/delivery-pending/reject")
    assert response.status_code == 302
    assert store["users"]["delivery-pending"]["verification_status"] == "rejected"


def test_admin_console_is_role_protected(client, login_as):
    login_as("customer-1")
    assert client.get("/admin/").status_code == 403


def test_non_delivery_user_gets_a_friendly_delivery_access_screen(client, login_as):
    login_as("admin-1")
    response = client.get("/delivery/")
    assert response.status_code == 200
    assert b"This page is for delivery partners" in response.data


def test_unverified_delivery_partner_sees_application_status(client, app, login_as):
    app.test_store["users"]["delivery-review"] = {
        "id": "delivery-review", "name": "Courier applicant", "email": "new-courier@example.test",
        "role": "delivery", "active": True, "verified": False,
        "verification_status": "pending", "session_version": 0,
    }
    login_as("delivery-review")
    response = client.get("/delivery/")
    assert response.status_code == 200
    assert b"application" in response.data.lower()
    assert b"administrator must approve the application" in response.data.lower()


def test_restaurant_can_update_legacy_pickup_address_and_pin(client, app, login_as):
    login_as("restaurant-1")
    response = client.post("/restaurant/location", data={
        "address": "28 Updated Kitchen Road, Hyderabad",
        "pickup_latitude": "17.401", "pickup_longitude": "78.451",
    })
    assert response.status_code == 302
    place = app.test_store["restaurants"]["restaurant-1"]
    assert place["address"] == "28 Updated Kitchen Road, Hyderabad"
    assert place["location"] == {"lat": 17.401, "lng": 78.451, "accuracy_m": 0.0}


def test_delivery_board_discovers_order_when_restaurant_marks_it_ready(client, app, login_as):
    app.test_store["orders"]["new-ready-order"] = {
        "id": "new-ready-order", "public_id": "READY42", "customer_id": "customer-1",
        "restaurant_id": "restaurant-1", "restaurant_name": "Test Kitchen",
        "status": "preparing", "address": "22 Customer Lane, Hyderabad",
        "delivery_location": {"lat": 17.43, "lng": 78.49}, "status_history": [],
    }
    app.test_store["delivery_jobs"]["new-ready-job"] = {
        "id": "new-ready-job", "order_id": "new-ready-order", "partner_id": None,
        "restaurant_id": "restaurant-1", "status": "unassigned",
    }
    login_as("delivery-1")
    assert client.get("/delivery/jobs/board-data").json["jobs"] == []
    login_as("restaurant-1")
    updated = client.post("/restaurant/orders/new-ready-order/status")
    assert updated.status_code == 302
    assert app.test_store["orders"]["new-ready-order"]["status"] == "ready"
    login_as("delivery-1")
    jobs = client.get("/delivery/jobs/board-data").json["jobs"]
    assert len(jobs) == 1
    assert jobs[0]["id"] == "new-ready-job"
    assert jobs[0]["pickup"] == {"lat": 17.412, "lng": 78.448}
    assert jobs[0]["dropoff"] == {"lat": 17.43, "lng": 78.49}


def test_delivery_claims_job_shares_location_and_customer_tracks_it(client, app, login_as):
    store = app.test_store
    store["orders"]["order-map"] = {
        "id": "order-map", "public_id": "ORDERMAP", "customer_id": "customer-1",
        "restaurant_id": "restaurant-1", "restaurant_name": "Test Kitchen",
        "status": "ready", "address": "12 Map Street, Hyderabad",
        "delivery_location": {"lat": 17.4, "lng": 78.5, "accuracy_m": 8},
        "status_history": [{"status":"placed", "created_at":"2026-05-01T12:00:00+00:00"}, {"status":"preparing", "created_at":"2026-05-01T12:05:00+00:00"}, {"status":"ready", "created_at":"2026-05-01T12:15:00+00:00"}], "payment_status": "simulated", "lines": [],
        "food_subtotal": 10000, "packaging_fee": 0, "tax_amount": 500,
        "delivery_fee_customer": 4000, "customer_credit": 0, "coupon_discount": 0,
        "delivery_actual_cost": 6000, "delivery_cost_payer": "platform", "total": 14500,
    }
    store["delivery_jobs"]["job-map"] = {
        "id": "job-map", "order_id": "order-map", "partner_id": None,
        "restaurant_id": "restaurant-1", "status": "unassigned",
        "destination_location": {"lat": 17.4, "lng": 78.5},
        "delivery_cost": 6000,
    }

    login_as("delivery-1")
    assert client.get("/delivery/").status_code == 200
    claimed = client.post("/delivery/jobs/job-map/claim")
    assert claimed.status_code == 302
    assert store["orders"]["order-map"]["status_history"][-1]["status"] == "delivery_assigned"
    location = client.post("/delivery/jobs/job-map/location", data={
        "latitude": "17.39", "longitude": "78.49", "accuracy": "9",
    })
    assert location.status_code == 200
    assert store["delivery_jobs"]["job-map"]["live_location"]["lat"] == 17.39
    assert client.get("/delivery/").status_code == 200
    map_data = client.get("/delivery/jobs/job-map/map-data")
    assert map_data.status_code == 200
    assert map_data.json["pickup"] == {"lat": 17.412, "lng": 78.448}
    assert map_data.json["dropoff"]["lat"] == 17.4
    assert map_data.json["dropoff"]["lng"] == 78.5

    login_as("restaurant-1")
    updated_location = client.post("/restaurant/location", data={
        "address": "30 Kitchen Road, Hyderabad", "pickup_latitude": "17.421",
        "pickup_longitude": "78.462",
    })
    assert updated_location.status_code == 302
    login_as("delivery-1")
    latest_map_data = client.get("/delivery/jobs/job-map/map-data")
    assert latest_map_data.json["pickup"] == {"lat": 17.421, "lng": 78.462, "accuracy_m": 0.0}

    login_as("customer-1")
    tracking = client.get("/customer/orders/order-map/tracking")
    assert tracking.status_code == 200
    assert tracking.json["live_location"] is None
    assert tracking.json["status"] == "assigned"
    assert tracking.json["order_status"] == "ready"
    assert tracking.json["status_history"][-1]["status"] == "delivery_assigned"
    detail = client.get("/customer/orders/order-map")
    assert detail.status_code == 200
    assert b"order-tracking-map" in detail.data
    assert b"tracking-map-toggle" in detail.data
    assert b'id="order-tracking-map"' in detail.data and b"hidden" in detail.data
    assert b".tracking-map[hidden]{display:none!important}" in detail.data
    login_as("delivery-1")
    picked_up = client.post("/delivery/jobs/job-map/picked-up")
    assert picked_up.status_code == 302
    login_as("customer-1")
    assert client.get("/delivery/jobs/job-map/map-data").status_code == 403
    tracking = client.get("/customer/orders/order-map/tracking")
    assert tracking.json["status"] == "picked_up"
    assert tracking.json["order_status"] == "picked_up"
    assert tracking.json["live_location"]["lng"] == 78.49
    assert tracking.json["status_history"][-1]["status"] == "picked_up"

    login_as("delivery-1")
    stopped = client.post("/delivery/jobs/job-map/location", data={"stop": "1"})
    assert stopped.status_code == 200
    assert store["delivery_jobs"]["job-map"]["location_sharing"] is False

    login_as("customer-1")
    tracking = client.get("/customer/orders/order-map/tracking")
    assert tracking.status_code == 200
    assert tracking.json["live_location"] is None


def test_unconfigured_firestore_health_endpoint_still_responds(monkeypatch):
    import app as app_package
    from app import create_app

    monkeypatch.setattr(app_package, "get_db", lambda: None)
    app = create_app(type("HealthConfig", (), {
        "TESTING": True, "SECRET_KEY": "health-test", "BRAND_NAME": "Dine Direct",
        "WTF_CSRF_ENABLED": False,
    }))
    response = app.test_client().get("/health")
    assert response.status_code == 503
    assert response.is_json
    assert response.json["status"] == "firestore_unavailable"


def test_demo_seed_includes_restaurant_and_delivery_coordinates(monkeypatch):
    import app.firestore as persistence

    store = {}

    def query(collection, field=None, equals=None, order_by=None, descending=False, limit=100):
        values = [dict(row) for row in store.get(collection, {}).values() if field is None or row.get(field) == equals]
        return values[:limit]

    def document(collection, doc_id):
        value = store.get(collection, {}).get(str(doc_id))
        return dict(value) if value else None

    def put(collection, doc_id, data, merge=False):
        bucket = store.setdefault(collection, {})
        prior = bucket.get(str(doc_id), {}) if merge else {}
        bucket[str(doc_id)] = {**prior, **dict(data), "id":str(doc_id)}

    def add(collection, data):
        doc_id = f"seed-{collection}-{len(store.setdefault(collection, {})) + 1}"
        put(collection, doc_id, data)

    monkeypatch.setattr(persistence, "get_db", lambda: object())
    monkeypatch.setattr(persistence, "query", query)
    monkeypatch.setattr(persistence, "document", document)
    monkeypatch.setattr(persistence, "put", put)
    monkeypatch.setattr(persistence, "add", add)
    monkeypatch.setenv("FLASK_ENV", "development")

    persistence.seed()
    restaurants = [row for row in store["restaurants"].values() if row.get("sample")]
    assert len(restaurants) == 5
    assert all(row.get("address") and row.get("location", {}).get("lat") and row.get("location", {}).get("lng") for row in restaurants)
    assert store["orders"]["demo-order-ready"]["status"] == "ready"
    assert store["orders"]["demo-order-ready"]["delivery_location"]["lat"] == 17.4058
    assert store["delivery_jobs"]["demo-order-ready-job"]["pickup_location"]["lat"] == 17.4126
    assert store["delivery_jobs"]["demo-order-ready-job"]["destination_location"]["lng"] == 78.4394

    persistence.seed()
    assert len([row for row in store["restaurants"].values() if row.get("sample")]) == 5
    assert len([row for row in store["orders"].values() if row.get("sample")]) == 2


def test_firestore_query_falls_back_when_composite_index_is_missing(monkeypatch):
    import app.firestore as persistence
    from google.api_core.exceptions import FailedPrecondition

    rows = [
        {"id": "older", "customer_id": "customer-1", "created_at": "2025-01-01T00:00:00+00:00"},
        {"id": "newer", "customer_id": "customer-1", "created_at": "2025-02-01T00:00:00+00:00"},
    ]

    class Snapshot:
        def __init__(self, row):
            self.row = row
            self.id = row["id"]

        def to_dict(self):
            return {key: value for key, value in self.row.items() if key != "id"}

    class QueryRef:
        def __init__(self, ordered=False):
            self.ordered = ordered

        def where(self, *args):
            return self

        def order_by(self, *args, **kwargs):
            return QueryRef(ordered=True)

        def limit(self, value):
            return self

        def stream(self, **kwargs):
            if self.ordered:
                raise FailedPrecondition("missing composite index")
            return iter(Snapshot(row) for row in rows)

    class FakeClient:
        def collection(self, name):
            return QueryRef()

    monkeypatch.setattr(persistence, "get_db", lambda: FakeClient())
    result = persistence.query("orders", "customer_id", "customer-1", "created_at", True, 100)

    assert [row["id"] for row in result] == ["newer", "older"]


def test_registered_get_and_post_endpoints_do_not_return_server_errors(app):
    client = app.test_client()
    values = {
        "slug": "test-kitchen", "kind": "restaurants", "name": "privacy",
        "token": "invalid-token", "plan_id": "missing-plan",
        "subscription_id": "missing-subscription", "restaurant_id": "restaurant-1",
        "user_id": "delivery-1", "order_id": "missing-order",
        "notification_id": "missing-notification", "address_id": "missing-address",
        "item_id": "item-1", "job_id": "missing-job", "action": "claim",
        "refund_id": "missing-refund", "message_id": "missing-message",
        "filename": "missing-file",
    }
    roles_by_blueprint = {
        "customer": ("customer-1", "0"), "restaurant": ("restaurant-1", "0"),
        "delivery": ("delivery-1", "0"), "admin": ("admin-1", "0"),
    }

    for rule in app.url_map.iter_rules():
        if rule.endpoint == "static":
            continue
        path = rule.rule
        for variable in rule.arguments:
            path = path.replace(f"<{variable}>", values.get(variable, "missing"))
        for method in sorted(rule.methods & {"GET", "POST"}):
            blueprint = rule.endpoint.split(".", 1)[0]
            identity = roles_by_blueprint.get(blueprint)
            if rule.endpoint == "main.start_trial":
                identity = roles_by_blueprint["restaurant"]
            elif rule.endpoint in ("main.activate_plan", "main.cancel_subscription"):
                identity = roles_by_blueprint["customer"]
            if identity:
                with client.session_transaction() as session:
                    session["_user_id"] = "|".join(identity)
                    session["_fresh"] = True
            response = client.open(path, method=method)
            assert response.status_code < 500, f"{method} {path}: {response.status_code}"
