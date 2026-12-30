# Dine Direct

A Hyderabad-first food ordering MVP built with Flask and Cloud Firestore as its only application database. The trusted Flask server uses Firebase Admin SDK and server-side sessions; it does not use SQL databases or the Firebase client SDK.

## Implementation plan and architecture

The app uses a Flask application factory and route blueprints for public pages, authentication, customer, restaurant, delivery and admin workflows. Firestore holds accounts, restaurants with embedded menu items, plans, subscriptions, order snapshots, delivery jobs, contact messages and audit entries. Order prices are recalculated on the server and stored in paise.

The first end-to-end workflow is customer registration → browse verified restaurant → add menu item → review itemized checkout → development mock payment → restaurant status workflow → delivery assignment and completion. Admin reviews restaurant and delivery partner applications. Restaurant and delivery operations are restricted to verified users and ownership/assignment checks are enforced server-side.

## Features

- Responsive Dine Direct brand experience and public restaurant discovery.
- Password-hashed accounts with customer, restaurant, delivery and admin roles.
- CSRF protection, server-side role gates and HTTP-only sessions.
- Restaurant onboarding, verification, menu creation and order workflow.
- Restaurant menu editing, availability controls, open/closed status, and subscription history.
- Single-restaurant cart and server-side price recomputation.
- Saved addresses, favorites, post-delivery reviews, one-time offer codes, and a development Customer Plus membership with capped delivery credits.
- Customer order cancellation before acceptance, refund requests, admin review, and in-app notifications.
- One-time development password recovery and email verification links; production delivery requires an email provider.
- Itemized food, estimated tax, packaging, customer delivery fee, platform fee and actual delivery cost accounting.
- Configurable sample Starter, Growth and Customer Plus plan records.
- Development-only test checkout, visibly identified as simulated, and cash on delivery with payment due on delivery. Production checkout allows cash on delivery; simulated test checkout is disabled there.
- Contact message storage, delivery address snapshots, transactional delivery job claiming and audit log entries.
- Customer GPS pin capture at checkout, OSM maps for pickup/drop-off, and opt-in live delivery partner location sharing with customer-side order tracking.
- Delivery partner desk with application status, ready job claiming, pickup/delivery actions, live location controls, maps and completed-delivery history.
- Development sample restaurants and menus. No admin account is created by the general seed command.
- Genie AI conversational search and multi-turn cart edits, preference-based recommendations, mood and meal-time picks, photo dish matching, voice input and spoken replies, English/Hindi/Telugu/Hinglish replies, combo suggestions, order support, review summaries, and admin-only metric insights.

## Requirements and local setup

Python 3.10+ is recommended.

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
flask --app run.py seed-firestore
flask --app run.py run
```

Set `FIREBASE_PROJECT_ID` and either `FIREBASE_CREDENTIALS` to a protected service account JSON file path or configure Application Default Credentials. `python-dotenv` loads the `.env` file for local runs. Never commit service account credentials. Deploy `firestore.rules` and `firestore.indexes.json` with Firebase CLI. Open `http://127.0.0.1:5000`. Development sample restaurant login: `kitchen@example.test` / `sample-password`; use only locally. To create a one-time local demo administrator, explicitly set `FLASK_ENV=development` and run `flask --app run.py create-demo-admin`. The command refuses to create a second admin, prints a randomly generated password once, and requires an explicit development environment. Change that password before using the account beyond local development.

Set `SECRET_KEY` to a long random value. Without valid Firestore credentials, a connection setup screen is shown and `/health` returns 503. Run `flask --app run.py seed-firestore` after credentials are set; sample data is inserted only outside production.

## Vercel deployment

The project exports its Flask application from `index.py` and includes `vercel.json`. Import the GitHub repository into Vercel with the repository root as the Root Directory. Leave Build Command and Output Directory unset. Configure these environment variables for Production and Preview:

- `SECRET_KEY`: a unique, strong random value.
- `FIREBASE_PROJECT_ID`: your Firebase project ID.
- `FIREBASE_CREDENTIALS_JSON`: the complete service account JSON stored as a Vercel secret. Never commit or share this key.
- `APP_ENV=production`.

The application database is Cloud Firestore. Vercel Blob stores uploaded restaurant and menu images; connect the public Blob store to this Vercel project for Production and Preview. Vercel provides the Blob store ID and OIDC credentials automatically. Image URLs are saved in Firestore. Vercel uploads are limited to 4 MB per image. Firestore rules and indexes must be deployed separately. Do not run the development seed command against production. The in-memory rate limiter is per instance; configure `REDIS_URL` if shared rate limiting is required.

## Delivery maps and location sharing

Checkout lets customers request browser GPS access or place a delivery pin on an OpenStreetMap-powered map. The address text and coordinates are saved with the order. Restaurant onboarding requires its pickup address and pin; existing restaurants can edit these from their dashboard. Delivery partners see newly ready jobs and refreshed pickup/drop-off pins on a 10-second board refresh. Selecting a job's map button opens the full-screen route view, which requests the partner's current GPS position and provides road distance, estimated travel time and turn instructions to the restaurant before pickup, then to the customer after pickup. Route geometry and instructions use the configurable `OSRM_ROUTE_URL`. Customer order maps remain hidden until the customer selects “Show delivery map”; order states refresh every 8 seconds, and the partner's recent position is shown on that map after pickup. Continuous partner location sharing remains optional and stops when disabled or when a delivery completes. The app exposes the latest position and treats it as stale after 60 seconds. Browser geolocation requires permission and a secure context (HTTPS in deployment; localhost works for development). The default public OSRM routing endpoint is for development/light use; configure an appropriate service for production.

The maps use Leaflet and the standard OpenStreetMap tile service, with visible attribution. The tile service is community funded and best-effort; follow its [tile usage policy](https://operations.osmfoundation.org/policies/tiles/) and switch to a suitable OSM-based tile provider via `OSM_TILE_URL` if the app's usage grows. This implementation does not use the public Nominatim geocoder or send address text to a third party. Tile requests disclose the viewed map area and the visitor's network address to the tile provider.

## Configuration and integrations

`.env.example` contains placeholders only. A payment provider has not been integrated. Test checkout is simulation-only and cash on delivery remains due to the delivery partner; the app does not confirm cash collection. Provider order creation, signature and webhook verification, idempotency and refunds must be completed before enabling online payments. Never store card details or trust a frontend payment flag. The local seed creates the sample customer (`demo-customer@example.test`), delivery partner (`demo-delivery@example.test`) and sample kitchen (`kitchen@example.test`); each uses `sample-password` for local demonstrations only.

Address geocoding, SMS/OTP delivery, push messages and real payment processing are not connected. Delivery GPS requires partner permission and runs only when sharing is enabled; order status and delivery board updates use polling. Password reset and email verification links are shown only in development until a mail provider is configured. Development image uploads are validated and stored under `app/static/uploads`; Vercel image uploads use Vercel Blob while Firestore remains the application database.

Genie sends conversational requests and, when a user asks for photo search, the uploaded food image to Gemini from the Flask server. Photo searches are limited to 4 MB and the uploaded image is not stored. Voice uses browser speech APIs. Weather suggestions ask for browser location only after the user selects the weather shortcut and query Open-Meteo for current conditions; coordinates are not stored in the user profile. Genie can edit the existing cart, but checkout remains a separate confirmation and production payments are not available. Review summaries use stored reviews; admin insight summaries are based on capped samples and are not financial reporting.

## Database / economics

Money is entered and displayed in rupees; the app stores monetary values internally as integer paise for accurate calculations. Sample tax (5%) and delivery costs (₹40 customer fee, ₹60 actual delivery cost) are development policy only. Food order value is not platform revenue. Production settlement and margin reporting need a ledger and reconciliation integration.

### Firestore collections

| Collection | Stored data |
| --- | --- |
| `users` | User profile, normalized email, password hash, role and verification state |
| `restaurants` | Owner, profile, verification/open state, fees and embedded `items` menu array |
| `subscription_plans` | Audience, monthly price in paise, trial days and active state |
| `subscriptions` | User/plan IDs, start/end timestamps and status |
| `orders` | Customer and restaurant references, address, delivery choice, immutable line/price snapshots and totals |
| `financial_ledger` | Per-order development economics estimates; explicitly not a settlement or real-money ledger |
| `delivery_jobs` | Order reference, assigned delivery partner, state and delivery cost |
| `contact_messages` | Sender email, message, status and creation timestamp |
| `audit_logs` | Actor, action, target and creation timestamp |
| `notifications` | Per-user in-app messages with read state and optional application link |
| `reviews` | One rating and comment per delivered order |
| `coupons` | Offer code, discount rules, usage limits and redemption list |
| `refunds` | Customer refund request/review state; mock cancellation is explicitly simulated |
| `password_resets`, `email_verifications` | Hashed one-time token document IDs, owner, expiry and used state |
| `genie_conversations` | Per-user Genie chat history and recent catalogue context |
| `payment_events` | Reserved for verified provider webhook events; mock checkout does not write events |

Menu items live inside restaurant documents so restaurant profile and menu edits are saved together. `firestore.rules` denies direct client access; the Flask Admin SDK bypasses these rules, so route authorization remains mandatory. `firebase.json` points the Firebase CLI to the rules and composite indexes.

## Tests

The checked-in workflow tests still target the former SQLAlchemy implementation and need to be migrated to the Firestore Emulator before they can run against this architecture. No Firebase credentials are included in the project.

## Production checklist

- Use a dedicated least-privilege Firebase service account, a secret manager, HTTPS and a production WSGI server such as Gunicorn.
- Set a strong `SECRET_KEY`, `FLASK_ENV=production`, secure cookie configuration and strict allowed hosts at the edge.
- Configure production email delivery for the development password reset and verification flows; add account deletion/data-retention handling.
- Complete provider payment verification, webhook idempotency, refunds and settlement reconciliation.
- Add transactional locking/stock reservations, pricing rules, delivery credit eligibility and contribution margin ledger.
- Configure rate limiting with Redis in production; this MVP does not yet apply route-specific limits.
- Replace policy placeholders with reviewed terms, privacy, delivery and refund policies.
- Add backups/recovery, monitoring, logging redaction and operational incident procedures.

## Limitations

This remains an MVP, not a launch-ready marketplace. Real payment and refunds, email/OTP delivery, map routing/live tracking, settlement accounting and production operations require provider setup. Membership billing, coupons and refunds are development simulations. The rate limiter uses process memory unless `REDIS_URL` is configured. Checkout, addresses, favorites, reviews, in-app notifications and partner workflows run through Firestore. Page-specific CSS is embedded in each screen template; the shared base supplies navigation and footer markup only.
