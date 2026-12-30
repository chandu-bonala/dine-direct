# Dine Direct Architecture

## Overview

Dine Direct is a Flask food ordering application backed by Cloud Firestore. The Flask server owns authentication, authorization, catalogue and order rules, and all database access. Browser pages are rendered from Jinja templates; browser JavaScript supports interactive features such as maps, location sharing, and voice input.

## Main components

```text
Browser
  ├── Jinja pages and static assets
  ├── Forms and authenticated requests
  └── Optional browser capabilities: GPS, maps, speech
          │
          ▼
Flask application (run.py → app.create_app)
  ├── Blueprints: public, auth, customer, restaurant, admin, delivery
  ├── Login, CSRF protection, rate limiting, request guards
  ├── Server-side validation and commerce workflows
  ├── Firestore access layer (app/firestore.py)
  └── Genie integration (app/genie_ai.py)
          │
          ├── Firebase Admin SDK → Cloud Firestore
          ├── Google Gemini API (optional)
          ├── Vercel Blob (deployed image uploads)
          └── OpenStreetMap tiles / OSRM routes (map features)
```

### Application entry and setup

- `run.py` creates the Flask app through `app.create_app`; `index.py` exports the app for Vercel.
- `app/__init__.py` loads environment configuration, initializes extensions, registers route blueprints, loads authenticated users, checks Firestore availability, and defines health and development CLI commands.
- `config.py` contains application defaults and environment-based settings. Local secrets and provider credentials belong in environment variables or a local `.env` file; do not commit them.

### Routes and presentation

`app/routes.py` defines the public, auth, customer, restaurant, admin, and delivery blueprints. The route handlers enforce role, ownership, assignment, and workflow checks on the server. `app/templates/` contains the Jinja screens, and `app/static/` contains browser assets.

### Persistence

`app/firestore.py` is the persistence boundary around Firebase Admin and Cloud Firestore. It initializes the client from `FIREBASE_CREDENTIALS_JSON`, `FIREBASE_CREDENTIALS`, or Application Default Credentials and provides document, query, write, batch, and delete helpers. Firestore is the only application database. `app/models.py` provides a lightweight Flask-Login user object; it is not an ORM model.

Primary collections include users, restaurants, subscription plans and subscriptions, orders, delivery jobs, contact messages, audit logs, notifications, reviews, coupons, refunds, password resets, email verifications, Genie conversations, and reserved payment events. Menu items are embedded in restaurant documents. Monetary values are stored as integer paise, and order records keep price and address snapshots.

### Authentication and security boundaries

- Flask-Login manages sessions; user records and password hashes are stored in Firestore.
- CSRF protection applies to form requests. Session cookies are HTTP-only and use `SameSite=Lax`; secure cookies are enabled in production.
- Route handlers remain responsible for authorization because Firebase Admin operations bypass Firestore client security rules.
- Prices, availability, order state changes, and role-sensitive actions are checked by Flask. The browser and Gemini output are not trusted to authorize commerce actions.
- Firebase rules and indexes are maintained in `firestore.rules` and `firestore.indexes.json` and deployed separately.

## Core workflows

1. Customers register or sign in, browse verified restaurants, and build a single-restaurant cart.
2. Checkout revalidates menu availability and recalculates prices on the server before creating an order.
3. A restaurant updates its order status. Delivery jobs can be claimed and updated by eligible delivery partners.
4. Customers can view order status and, where enabled, delivery location. Location sharing is opt-in and browser GPS requires permission.
5. Admin routes handle restaurant and delivery applications, catalogue administration, refunds, inbox, audit, and operational views.

Development test payments are simulation-only. Checkout also supports cash on delivery, recorded as payment due to the delivery partner; the app does not confirm cash collection. Production checkout permits cash on delivery and disables test payments. Real online payment requires a provider integration with server-side verification, idempotency, webhooks, and reconciliation.

## Genie and external services

`app/genie_ai.py` uses the Gemini API when `GEMINI_API_KEY` is configured and provides local fallback responses when it is unavailable. Genie can interpret food search and cart requests, but Flask resolves catalogue records and validates any resulting operation. Model responses do not create orders or set trusted prices. Photo search sends the submitted image to Gemini when configured; the app documents a 4 MB photo-search limit and does not store that image.

Map screens use Leaflet with OpenStreetMap tiles. Route geometry and directions use the configured `OSRM_ROUTE_URL`. These external services receive the requests needed to render maps or calculate routes; review their usage and privacy terms for a production deployment.

Deployed image uploads use Vercel Blob. Firestore remains the application database. Local development image storage is under the app's upload path.

## Configuration and deployment

Important settings include `SECRET_KEY`, `FIREBASE_PROJECT_ID`, Firebase credentials, `GEMINI_API_KEY`, `GEMINI_MODEL`, `APP_ENV`, `OSM_TILE_URL`, `OSRM_ROUTE_URL`, and optionally `REDIS_URL`. Keep secret values out of source control. Production startup rejects the development secret key.

For local development, install `requirements.txt`, configure Firebase and a strong local secret in `.env`, then start with `flask --app run.py run`. The `seed-firestore` command creates development sample records only outside production. Do not run it against production. Vercel deployment uses `index.py` and `vercel.json`; production secrets and Blob configuration are set in the deployment environment.

## Tests and repository snapshot

Run the workflow suite with `.venv\\Scripts\\python.exe -m pytest -q` on Windows or `python -m pytest -q` in an activated environment. At the time this document was added, all 27 tests passed. Pytest emitted warnings about in-memory rate-limit storage and an unwritable local pytest cache; configure shared rate-limit storage for production.

The repository is `https://github.com/chandu-bonala/dine-direct.git`. The author identity configured in this checkout is `chandu-bonla <mithinchandubonala@gmail.com>`. The architecture document was prepared on the clean `main` branch after confirming the checkout matched `origin/main`.
