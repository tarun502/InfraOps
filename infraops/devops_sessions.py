"""Keep local sign-in and watched runs in memory across browser navigations."""

from dataclasses import dataclass, field
from secrets import token_urlsafe
from threading import Lock
from time import monotonic


COOKIE = 'infraops_devops'
SESSION_SECONDS = 8 * 60 * 60


@dataclass
class DevOpsSession:
    credentials: object
    expires: float
    watches: dict = field(default_factory=dict)
    completed: dict = field(default_factory=dict)
    pending: dict = field(default_factory=dict)
    lock: Lock = field(default_factory=Lock)

    def track(self, payload):
        key = (payload['project_id'], payload['build_id'])
        with self.lock:
            self.watches[key] = {field: payload[field] for field in ('project_id', 'project_name', 'build_id', 'url')}
            while len(self.watches) > 12:
                oldest = next(iter(self.watches))
                del self.watches[oldest]
                self.completed.pop(oldest, None)
                self.pending.pop(oldest, None)

    def record_pending(self, key, count):
        with self.lock:
            if key in self.watches:
                self.pending[key] = count

    def observed_pending(self):
        with self.lock:
            if not any(value is not None for value in self.pending.values()):
                return None
            return sum(value or 0 for value in self.pending.values())

    def snapshot(self):
        with self.lock:
            return list(self.watches.values())

    def terminal_result(self, key):
        with self.lock:
            return self.completed.get(key)

    def save_terminal(self, key, response):
        with self.lock:
            if key in self.watches:
                self.completed[key] = response


class DevOpsSessions:
    def __init__(self):
        self.sessions = {}
        self.lock = Lock()

    def get(self, token):
        with self.lock:
            self._expire()
            return self.sessions.get(token)

    def replace(self, old_token, credentials):
        token = token_urlsafe(32)
        with self.lock:
            self._expire()
            self.sessions.pop(old_token, None)
            if len(self.sessions) >= 20:
                self.sessions.pop(next(iter(self.sessions)))
            self.sessions[token] = DevOpsSession(credentials, monotonic() + SESSION_SECONDS)
        return token

    def remove(self, token):
        with self.lock:
            self.sessions.pop(token, None)

    def _expire(self):
        now = monotonic()
        self.sessions = {token: session for token, session in self.sessions.items() if session.expires > now}
