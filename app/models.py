"""Lightweight authenticated user representation backed by Firestore documents."""
from flask_login import UserMixin


class User(UserMixin):
    def __init__(self, user_id, data):
        self.id = str(user_id)
        self.name = data.get("name", "")
        self.email = data.get("email", "")
        self.password_hash = data.get("password_hash", "")
        self.role = data.get("role", "customer")
        self.active = data.get("active", True)
        self.verified = data.get("verified", False)
        self.session_version = int(data.get("session_version", 0))

    @property
    def is_active(self):
        return bool(self.active)

    def set_password(self, password):
        from werkzeug.security import generate_password_hash
        self.password_hash = generate_password_hash(password)

    def get_id(self):
        return f"{self.id}|{self.session_version}"

    def check_password(self, password):
        from werkzeug.security import check_password_hash
        return bool(self.password_hash) and check_password_hash(self.password_hash, password)
