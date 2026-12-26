from copy import deepcopy

import pytest

import app as app_package
import app.routes as routes
from app import create_app
from app.firestore import wrap


class TestConfig:
    TESTING = True
    SECRET_KEY = "route-test-secret"
    WTF_CSRF_ENABLED = False
    BRAND_NAME = "Dine Direct"
    FLASK_ENV = "testing"
    RATELIMIT_STORAGE_URI = "memory://"


@pytest.fixture
def app(monkeypatch):
    store = {
        name: {}
        for name in (
            "users", "restaurants", "reviews", "orders", "subscriptions",
            "subscription_plans", "notifications", "delivery_jobs", "refunds",
            "coupons", "financial_ledger", "contact_messages", "audit_logs",
            "genie_conversations",
        )
    }

    def insert(collection, doc_id, data):
        store[collection][str(doc_id)] = dict(data, id=str(doc_id))

    for user_id, role in (
        ("customer-1", "customer"), ("restaurant-1", "restaurant"),
        ("delivery-1", "delivery"), ("admin-1", "admin"),
    ):
        insert("users", user_id, {
            "name": role.title(), "email": f"{role}@example.test", "role": role,
            "active": True, "verified": True, "session_version": 0, "favorites": [],
            "saved_addresses": [],
        })

    insert("restaurants", "restaurant-1", {
        "owner_id": "restaurant-1", "name": "Test Kitchen", "slug": "test-kitchen",
        "description": "A neighbourhood kitchen.", "cuisine": "Hyderabadi",
        "area": "Banjara Hills", "address": "12 Test Kitchen Road, Hyderabad",
        "location": {"lat": 17.412, "lng": 78.448}, "verified": True, "is_open": True,
        "packaging_fee": 0,
        "items": [{
            "id": "item-1", "name": "Rice Bowl", "description": "Fresh and filling.",
            "category": "Mains", "price": 10000, "available": True,
            "vegetarian": True,
        }],
    })

    def document(collection, doc_id):
        value = store.get(collection, {}).get(str(doc_id))
        return wrap(deepcopy(value)) if value else None

    def query(collection, field=None, equals=None, order_by=None, descending=False, limit=100):
        values = [
            deepcopy(value) for value in store.get(collection, {}).values()
            if field is None or value.get(field) == equals
        ]
        if order_by:
            values.sort(key=lambda value: str(value.get(order_by, "")), reverse=descending)
        return [wrap(value) for value in values[:limit]]

    def put(collection, doc_id, data, merge=False):
        prior = store.setdefault(collection, {}).get(str(doc_id), {}) if merge else {}
        store[collection][str(doc_id)] = {**prior, **deepcopy(data), "id": str(doc_id)}
        return document(collection, doc_id)

    def add(collection, data):
        doc_id = f"test-{collection}-{len(store.setdefault(collection, {})) + 1}"
        put(collection, doc_id, data)
        return document(collection, doc_id)

    def put_many(documents):
        for collection, doc_id, data in documents:
            put(collection, doc_id, data)

    class Snapshot:
        def __init__(self, value):
            self.exists = value is not None
            self.value = value

        def to_dict(self):
            return deepcopy(self.value)

    class DocumentRef:
        def __init__(self, collection, doc_id):
            self.collection = collection
            self.doc_id = str(doc_id)

        def get(self, transaction=None):
            return Snapshot(store.get(self.collection, {}).get(self.doc_id))

        def update(self, data):
            store.setdefault(self.collection, {}).setdefault(self.doc_id, {}).update(deepcopy(data))

    class FakeTransaction:
        def get(self, ref):
            return ref.get(transaction=self)

        def update(self, ref, data):
            ref.update(data)

    class FakeClient:
        def collection(self, name):
            return type("Collection", (), {
                "document": lambda _, doc_id: DocumentRef(name, doc_id),
            })()

        def transaction(self):
            return FakeTransaction()

    fake_client = FakeClient()
    from google.cloud import firestore as firestore_sdk
    monkeypatch.setattr(firestore_sdk, "transactional", lambda callback: lambda transaction: callback(transaction))
    monkeypatch.setattr(routes, "document", document)
    monkeypatch.setattr(routes, "query", query)
    monkeypatch.setattr(routes, "put", put)
    monkeypatch.setattr(routes, "add", add)
    monkeypatch.setattr(routes, "put_many", put_many)
    monkeypatch.setattr(routes, "get_db", lambda: fake_client)
    monkeypatch.setattr(app_package, "document", document)
    monkeypatch.setattr(app_package, "get_db", lambda: fake_client)

    flask_app = create_app(TestConfig)
    flask_app.test_store = store
    yield flask_app


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def login_as(client):
    def login(user_id):
        with client.session_transaction() as session:
            session["_user_id"] = f"{user_id}|0"
            session["_fresh"] = True
    return login
