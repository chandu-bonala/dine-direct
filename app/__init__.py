from pathlib import Path
from datetime import datetime, timezone
import os
import secrets
from uuid import uuid4

from dotenv import load_dotenv
from flask import Flask, render_template

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(_PROJECT_ROOT / ".env")

from .extensions import login_manager, csrf, limiter
from .firestore import FirestoreUnavailable, document, get_db, put, query, setup_error
from .models import User
from config import Config


def create_app(config_object=Config):
    # `python run.py` does not load .env automatically (the Flask CLI does).
    # Resolve it from this package so Firestore credentials are available no
    # matter which working directory starts the application.
    load_dotenv(_PROJECT_ROOT / ".env")
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(config_object)
    if (
        os.getenv("VERCEL") == "1"
        or os.getenv("APP_ENV", "").lower() == "production"
        or os.getenv("FLASK_ENV", "").lower() == "production"
    ) and (
        not app.config.get("SECRET_KEY") or app.config["SECRET_KEY"] == "dev-only-change-me"
    ):
        raise RuntimeError("Set a strong SECRET_KEY in the production environment before starting Dine Direct.")
    if os.getenv("VERCEL") == "1" and not os.getenv("FIREBASE_STORAGE_BUCKET"):
        raise RuntimeError("Set FIREBASE_STORAGE_BUCKET before starting Dine Direct on Vercel.")
    login_manager.init_app(app)
    csrf.init_app(app)
    limiter.init_app(app)
    from .routes import main, auth, customer, restaurant, admin, delivery
    for bp in (main, auth, customer, restaurant, admin, delivery):
        app.register_blueprint(bp)

    @login_manager.user_loader
    def load_user(user_id):
        try:
            uid, version = user_id.rsplit("|", 1)
        except ValueError:
            uid, version = user_id, "0"
        data = document("users", uid)
        if not data or not data.get("active", True) or int(data.get("session_version", 0)) != int(version):
            return None
        return User(uid, data)

    @app.context_processor
    def inject_brand():
        return {"brand": app.config["BRAND_NAME"], "firestore_ready": get_db() is not None}

    @app.errorhandler(503)
    def firestore_unavailable(error):
        return render_template("setup.html", message=setup_error() or "Connect Firebase Firestore to continue."), 503

    @app.errorhandler(FirestoreUnavailable)
    def firestore_request_failed(error):
        app.logger.error("Firestore %s failed: %r", error.operation, error.__cause__)
        return render_template(
            "setup.html",
            message="Firestore could not complete this request. Check the server log and try again.",
        ), 503

    @app.before_request
    def ensure_firestore():
        from flask import request
        if request.endpoint in ("static", "health", "main.health"):
            return None
        if get_db() is None:
            return firestore_unavailable(None)

    @app.get("/health")
    def health():
        from flask import jsonify
        return jsonify({"status":"ok" if get_db() else "firestore_unavailable", "database":"firestore"}), 200 if get_db() else 503

    @app.cli.command("seed-firestore")
    def seed_firestore():
        from .firestore import seed
        seed()
        print("Firestore plans and development sample are ready.")

    @app.cli.command("create-demo-admin")
    def create_demo_admin():
        """Create a one-time local demo administrator and print its password."""
        import click
        from werkzeug.security import generate_password_hash

        environment = (os.getenv("APP_ENV") or os.getenv("FLASK_ENV") or "").lower()
        if environment != "development":
            raise click.ClickException(
                "Demo administrator creation requires APP_ENV=development or FLASK_ENV=development."
            )
        email = "admin@example.test"
        if query("users", "email", email, limit=1):
            raise click.ClickException(f"{email} is already in use. No account was changed.")
        if query("users", "role", "admin", limit=1):
            raise click.ClickException("An administrator already exists. No additional admin was created.")
        password = secrets.token_urlsafe(24)
        user_id = uuid4().hex
        put("users", user_id, {
            "name": "Dine Direct Demo Admin", "email": email,
            "password_hash": generate_password_hash(password), "role": "admin",
            "active": True, "verified": True, "email_verified": True,
            "session_version": 0, "created_at": datetime.now(timezone.utc).isoformat(),
            "sample": True,
        })
        click.echo("Demo admin created. Save this one-time password now:")
        click.echo(f"Email: {email}")
        click.echo(f"Password: {password}")
        click.echo("Change this password before using the account outside local development.")

    return app
