"""Sessions live in memory only: no password is ever written to disk, and a restart logs everybody out."""
import hmac
import json
import secrets
import sys
import time
from collections import deque
from dataclasses import dataclass, field


@dataclass
class Action:
    """A change that waits for confirmation. The browser only gets its ID, never the SQL to execute."""
    title: str
    feature: str
    statements: list            # [(node or None, SQL)]
    back: str
    warning: str = ""
    word: str = ""              # must be typed to confirm
    shown: list = None          # SQL without secrets
    settings: dict = field(default_factory=dict)
    independent: bool = False   # go on with the next statement when one fails
    free_text: bool = False     # typed by a person: never written to the audit log
    reveal: str = field(default="", repr=False)     # a generated password, shown once after success
    created: float = field(default_factory=lambda: time.time())

    def display(self):
        return self.shown or [sql for _, sql in self.statements]


@dataclass
class Session:
    login: object               # clickhouse.Login
    version: str = ""
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    created: float = field(default_factory=lambda: time.time())
    used: float = field(default_factory=lambda: time.time())
    actions: dict = field(default_factory=dict)
    history: deque = field(default_factory=lambda: deque(maxlen=20), repr=False)      # (time, SQL, outcome), only here
    runs: dict = field(default_factory=dict)        # query ID -> node or None, for statements this session may cancel

    @property
    def user(self):
        return self.login.user

    def remember(self, sql, outcome):
        if len(sql) <= 20000:
            for old in [h for h in self.history if h[1] == sql]:
                self.history.remove(old)
            self.history.appendleft((time.strftime("%H:%M:%S", time.gmtime()), sql, outcome))

    def propose(self, action):
        now = time.time()
        self.actions = {k: a for k, a in self.actions.items() if now - a.created < 600}
        while len(self.actions) >= 10:
            self.actions.pop(next(iter(self.actions)))
        key = secrets.token_urlsafe(16)
        self.actions[key] = action
        return key

    def peek(self, key):
        action = self.actions.get(key)
        return action if action and time.time() - action.created < 600 else None

    def take(self, key):
        action = self.actions.pop(key, None)        # once only
        return action if action and time.time() - action.created < 600 else None


class Sessions:
    def __init__(self, idle, longest, most=200):
        self.idle, self.longest, self.most, self.all = idle, longest, most, {}

    def add(self, session):
        self.expire()
        key = secrets.token_urlsafe(32)
        while len(self.all) >= self.most:       # bounded memory: the one unused for longest goes
            del self.all[min(self.all, key=lambda k: self.all[k].used)]
        self.all[key] = session
        return key

    def get(self, key, touch=True):
        self.expire()
        session = self.all.get(key or "")
        if session and touch:       # an automatic refresh does not keep a session alive
            session.used = time.time()
        return session

    def drop(self, key):
        self.all.pop(key or "", None)

    def expire(self):
        now = time.time()
        for key in [k for k, s in self.all.items() if now - s.used > self.idle or now - s.created > self.longest]:
            del self.all[key]


class Throttle:
    """At most `limit` failed logins per key in `window` seconds."""

    def __init__(self, limit=5, window=300):
        self.limit, self.window, self.failed = limit, window, {}

    def blocked(self, *keys):
        now = time.time()
        for k in list(self.failed):
            self.failed[k] = [t for t in self.failed[k] if now - t < self.window]
            if not self.failed[k]:
                del self.failed[k]
        return any(len(self.failed.get(k, ())) >= self.limit for k in keys)

    def fail(self, *keys):
        for k in keys:
            self.failed.setdefault(k, []).append(time.time())

    def forgive(self, *keys):
        """The attempt is counted before the password is checked, so parallel attempts cannot pass the limit."""
        for k in keys:
            if self.failed.get(k):
                self.failed[k].pop()


def same(a, b):
    return hmac.compare_digest((a or "").encode(), (b or "").encode())


def audit(event, session=None, address="", **details):
    """One JSON line per login and per change on stdout. ClickHouse additionally has it in system.query_log."""
    print(json.dumps({"audit": event, "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                      "user": session.user if session else details.pop("user", ""), "address": address, **details}), file=sys.stdout, flush=True)
