import json
import re
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).parents[1]))

from app.clickhouse import ClickHouse      # noqa: E402
from app.config import FLAGS, Settings     # noqa: E402
from app.main import create_app            # noqa: E402

ORIGIN = {"origin": "http://localhost"}
ALL = frozenset(f.key for f in FLAGS)


class Browser:
    """A logged-in person: follows forms, sends the CSRF token and the Origin header."""

    def __init__(self, client):
        self.http = client

    def login(self, user="admin", password="right-password"):
        token = re.search(r'name="token" value="([^"]+)"', self.http.get("/login").text)[1]
        return self.http.post("/login", data={"user": user, "password": password, "token": token}, headers=ORIGIN, follow_redirects=False)

    @property
    def csrf(self):
        return re.search(r'name="csrf" value="([^"]+)"', self.http.get("/flags").text)[1]

    def read(self, url, **query):
        page = self.http.get(url, params=query or None)
        assert page.status_code == 200, page.text
        return page.text

    def get(self, url, **query):
        return self.http.get(url, params=query or None)

    def post(self, url, **data):
        return self.http.post(url, data={"csrf": self.csrf, **data}, headers=ORIGIN)

    def change(self, url, word=None, **data):
        """Propose and confirm. Returns the confirm page and the result page."""
        shown = self.post(url, **data)
        assert "/confirm/" in str(shown.url), shown.text
        return shown, self.post(str(shown.url.path), **({"word": word} if word else {}))


NUMBERS = {"AS version, CAST(": {"version": "26.8.1.1", "n": {"Uptime": 6000, "MemoryTracking": 1, "max_server_memory_usage": 100, "disk_used": 90, "disk_size": 100}},
           "/ 60000000 AS cores": {"queries": 1, "rows": 1, "failed": 0, "cores": 1}}


class FakeClickHouse:
    """Answers every statement like a small server. `replies` maps a piece of SQL to rows or to an error text."""

    def __init__(self):
        self.sent, self.replies, self.down, self.readonly, self.others = [], {}, set(), 0, set()

    def __call__(self, request):
        sql, params = request.content.decode(), dict(request.url.params)
        if request.url.host in self.down:
            raise httpx.ConnectError("down", request=request)
        self.sent.append((request.url.host, sql, params))
        if request.headers["authorization"] != httpx.BasicAuth("admin", "right-password")._auth_header and request.headers["authorization"] not in self.others:
            return httpx.Response(403, text="Code: 516. DB::Exception: admin: Authentication failed. (AUTHENTICATION_FAILED) (version 26.8)", headers={"x-clickhouse-exception-code": "516"})
        for piece, reply in list(self.replies.items()):
            if piece in sql:
                if isinstance(reply, str):
                    return httpx.Response(500, text=reply, headers={"x-clickhouse-exception-code": "1"})
                return self.table(reply)
        if "currentUser()" in sql:
            return self.table([{"user": "admin", "version": "26.8.1.1", "readonly": self.readonly}])
        for piece, row in NUMBERS.items():
            if piece in sql:
                return self.table([row])
        if "getMacro" in sql or "uniqExact(shard_num)" in sql:
            return self.table([{"shard": "01", "n": 1}])
        if "toStartOfInterval" in sql:
            names = re.findall(r" AS (\w+)", sql.partition(" FROM ")[0])
            return self.table([{**dict.fromkeys(names, 1.5), "t": 1800000000 + 60 * i} for i in range(6)])
        return self.table([]) if sql.lstrip().startswith(("SELECT", "SHOW")) else httpx.Response(200, text="")

    @staticmethod
    def table(rows):
        names = list(rows[0]) if rows else ["x"]
        return httpx.Response(200, text=json.dumps({"meta": [{"name": n, "type": "String"} for n in names], "data": [[r[n] for n in names] for r in rows]}))


@pytest.fixture
def server():
    return FakeClickHouse()


@pytest.fixture
def make(server):
    """make(flag, ..., setting=value) starts a console that talks to the fake server."""
    opened = []

    def build(*flags, **settings):
        s = Settings(**{"nodes": ("n1", "n2"), "cookie_secure": False, "flags": frozenset(flags), "allowed_hosts": ("localhost",), **settings})
        client = TestClient(create_app(s, ClickHouse(s, httpx.MockTransport(server))), base_url="http://localhost")
        client.__enter__()
        opened.append(client)
        return Browser(client)
    yield build
    for client in opened:
        client.__exit__(None, None, None)
