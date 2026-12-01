from flask_login import LoginManager
from flask_wtf.csrf import CSRFProtect
from functools import wraps
from threading import Lock
from time import monotonic
from flask import abort, request

try:
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address
    limiter = Limiter(key_func=get_remote_address, default_limits=[])
except ImportError:
    class LocalLimiter:
        """Small per-process fallback for local runs before dependencies are installed."""
        def __init__(self):
            self._hits = {}
            self._lock = Lock()

        def init_app(self, app):
            self.app = app

        def limit(self, rule, methods=None):
            count, _, period = rule.partition(" per ")
            max_hits = int(count)
            seconds = 3600 if period.startswith("hour") else 60
            def decorate(fn):
                @wraps(fn)
                def wrapped(*args, **kwargs):
                    if methods and request.method not in methods:
                        return fn(*args, **kwargs)
                    key = (request.remote_addr, request.endpoint, rule)
                    now = monotonic()
                    with self._lock:
                        hits = [at for at in self._hits.get(key, []) if at > now - seconds]
                        if len(hits) >= max_hits:
                            abort(429)
                        hits.append(now)
                        self._hits[key] = hits
                    return fn(*args, **kwargs)
                return wrapped
            return decorate

    limiter = LocalLimiter()

login_manager = LoginManager()
login_manager.login_view = "auth.login"
csrf = CSRFProtect()
