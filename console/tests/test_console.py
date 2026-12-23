"""Unit tests with a fake ClickHouse. No network is needed."""
import asyncio
import json
import os
import re
import time
from pathlib import Path

import httpx
import pytest
from conftest import ALL, ORIGIN, Browser, FakeClickHouse
from fastapi.testclient import TestClient

from app import change, charts, config, health, read, sqlgen as gen
from app.clickhouse import ClickHouse, ClickHouseError, Login
from app.security import Action, Session, Sessions, Throttle
from app.web import writer

TABLE = [{"database": "app", "table": "t", "engine": "ReplicatedMergeTree", "ddl": "CREATE", "engine_full": "x", "partition_key": "", "sorting_key": "", "replicated_db": 1, "comment": "", "total_rows": 1, "total_bytes": 1, "active_parts": 1, "changed": ""}]
EVIL = "x`; DROP TABLE a; --"


# ---- sqlgen ----

@pytest.mark.parametrize("name, quoted", [("a", "`a`"), ("a`b", "`a\\`b`"), ("a\\", "`a\\\\`"), ("a\\`b", "`a\\\\\\`b`"), (EVIL, "`x\\`; DROP TABLE a; --`")])
def test_ident(name, quoted):
    assert gen.ident(name) == quoted


@pytest.mark.parametrize("value, quoted", [("a'b", "'a\\'b'"), ("\\", "'\\\\'"), ("\\' OR 1", "'\\\\\\' OR 1'")])
def test_lit(value, quoted):
    assert gen.lit(value) == quoted


@pytest.mark.parametrize("call", [
    lambda: gen.ident(""), lambda: gen.ident("a\nb"), lambda: gen.ident("x" * 201), lambda: gen.lit("a\0"), lambda: gen.new_name(EVIL), lambda: gen.new_name("1a"),
    lambda: gen.password_clause("short"), lambda: gen.hosts(""), lambda: gen.hosts("0.0.0.0/0"), lambda: gen.hosts("::/0"), lambda: gen.hosts("10.0.0.1' OR"), lambda: gen.until("2027-13-01"),
    lambda: gen.create_user("a", "x" * 16, "10.0.0.1", []), lambda: gen.grant("r", ["ALL"], "a", "b"), lambda: gen.grant("r", ["SELECT"], "*", ""), lambda: gen.grant("r", ["DROP TABLE"], "a", "b", "c"),
    lambda: gen.quota("q", "r", "1", "", "", ""), lambda: gen.quota("q", "r", "1", "1; DROP", "", ""), lambda: gen.row_policy("p", "a", "t", "1 -- x", "r"), lambda: gen.row_policy("p", "a", "t", "1 # x", "r"),
    lambda: gen.row_policy("p", "a", "*", "1", "r"), lambda: gen.partition_id("1' OR"), lambda: gen.backup_name("manual-1', 'x"), lambda: gen.drop("TABLE", "x"), lambda: gen.ttl("a", "t", "d", "0"), lambda: gen.ttl("a", "t", "d", "36500"),
    lambda: gen.restore("c", "cl", "full-1", "", "app", "new`db", False), lambda: gen.restore("c", "cl", "full-1", "x' y", "app", "new", False)])
def test_refused(call):
    with pytest.raises(gen.Invalid):
        call()


def test_password_is_hashed_and_hidden():
    sql = gen.create_user("ayse", "a-very-long-password", "10.0.2.7/24, 10.1.1.1", ["analyst"], "2027-03-31")
    assert "a-very-long-password" not in " ".join(sql)
    assert "HOST IP '10.0.2.0/24', '10.1.1.1/32'" in sql[0] and "VALID UNTIL '2027-03-31'" in sql[0]
    assert re.search("[0-9A-F]{64}", sql[0]) and not re.search("[0-9A-F]{64}", gen.hide(sql[0]))
    assert gen.set_password("a", "x" * 16, True).startswith("ALTER USER `a` ADD IDENTIFIED")


def test_statements():
    assert gen.grant("r", ["SELECT"], "app", "t", "a b`") == "GRANT SELECT(`a`, `b\\``) ON `app`.`t` TO `r`"
    assert gen.grant("r", ["SELECT", "INSERT"], "app", "") == "GRANT SELECT, INSERT ON `app`.* TO `r`"
    row = {"access_type": "SELECT", "access_object": "", "database": "app", "table": None, "column": None, "is_partial_revoke": 0}
    assert gen.revoke_row(row, "r") == "REVOKE SELECT ON `app`.* FROM `r`"
    assert gen.ttl("app", "t", "ts", "90") == "ALTER TABLE `app`.`t` MODIFY TTL toDateTime(`ts`) + INTERVAL 90 DAY"
    create, restore = gen.restore("backup_s3", "ch_cluster", "incr-1", "full-1", "app", "app_new", False)
    assert create.endswith("ENGINE = Replicated('/clickhouse/databases/app_new', '{shard}', '{replica}')") and "ON CLUSTER" in create
    assert "base_backup = S3(`backup_s3`, 'full-1')" in restore and "ON CLUSTER" not in restore
    assert "ON CLUSTER" in gen.restore("backup_s3", "ch_cluster", "full-1", "", "app", "app_new", True)[1]


def test_second_row_policy_does_not_open_the_first():
    assert gen.row_policy("p", "a", "t", "x = 1", "r1")[0] == "CREATE ROW POLICY `p_others` ON `a`.`t` USING 1 TO ALL EXCEPT `r1`"
    existing = [{"short_name": "p_others", "apply_to_all": 1, "is_restrictive": 0, "apply_to_list": [], "apply_to_except": ["r1"], "storage": "replicated"},
                {"short_name": "p", "apply_to_all": 0, "is_restrictive": 0, "apply_to_list": ["r1"], "apply_to_except": [], "storage": "replicated"}]
    assert gen.row_policy("p2", "a", "t", "x = 2", "r2", existing)[0] == "ALTER ROW POLICY `p_others` ON `a`.`t` TO ALL EXCEPT `r1`, `r2`"
    assert "EXCEPT `r1`, `r2`" in gen.row_policy("p2", "a", "t", "x = 2", "r2", existing[1:])[0]


def test_profiles():
    assert gen.create_profile("p", [("max_threads", "2", "", "8", "CONST")], "base", "r") == "CREATE SETTINGS PROFILE `p` SETTINGS INHERIT 'base', max_threads = '2' MAX '8' CONST TO `r`"
    for bad in (("a b", "1"), ("max_threads", ""), ("max_threads", "1", "", "", "CONST, readonly = 0")):
        with pytest.raises(gen.Invalid):
            gen.setting(*bad)
    assert gen.setting("x", "1', readonly = '0") == "x = '1\\', readonly = \\'0'"


# ---- settings ----

HERE = Path(__file__).parents[1]


@pytest.fixture
def files(tmp_path):
    def write(data=None, secret=None, mode=0o400):
        paths = tmp_path / "config.json", tmp_path / "secret.json"
        for path, content in zip(paths, (data, secret)):
            path.unlink(missing_ok=True)
            if content is not None:
                path.write_text(content if isinstance(content, str) else json.dumps(content))
        if secret is not None:
            os.chmod(paths[1], mode)
        return config.load(*map(str, paths))
    return write


NODE = {"clickhouse": {"nodes": ["a", "b"]}}


def test_example_files_are_complete(files):
    data, secret = (json.loads((HERE / n).read_text()) for n in ("config.json.example", "secret.json.example"))
    s = files(data, secret)
    assert not s.flags and not s.monitor_user and set(data["features"]) == {f.key for f in config.FLAGS} and set(secret) == set(config.SECRET_KEYS)
    default = config.Settings(nodes=s.nodes)
    assert s == default                                                                        # the example shows the real defaults
    assert {(a, b) for a in config.KEYS for b in config.KEYS[a]} - {(a, b) for a in data if a in config.KEYS for b in data[a]} == {("web", "listen_host"), ("web", "listen_port")}


def test_flags(files):
    assert not files(NODE).flags
    s = files({**NODE, "features": {"sql_read": True, "tables": True, "users": False}})
    assert s.on("sql_read") and s.on("tables") and not s.on("users") and s.nodes == ("a", "b")
    s = files({**NODE, "features": {"sql_read": True, "tables": True}, "read_only": True})
    assert s.on("sql_read") and not s.on("tables")


@pytest.mark.parametrize("data, names", [
    ({}, "clickhouse.nodes"), ({"clickhouse": {"nodes": []}}, "clickhouse.nodes"), ({"clickhouse": {"nodes": ["http://a:8123"]}}, "clickhouse.nodes"), ({"clickhouse": {"nodes": ["a", "a"]}}, "clickhouse.nodes"),
    ({"clickhouse": {"nodes": "a"}}, "clickhouse.nodes"), ({"clickhouse": {"nodes": [1]}}, "clickhouse.nodes"), ({**NODE, "feature": {}}, "feature"), ({**NODE, "features": {"user": True}}, "features.user"),
    ({**NODE, "features": {"users": "true"}}, "features.users"), ({**NODE, "features": {"users": 1}}, "features.users"), ({**NODE, "read_only": "yes"}, "read_only"), ({**NODE, "limits": {"sql_max_rows": "10"}}, "limits.sql_max_rows"),
    ({**NODE, "limits": {"sql_max_rows": True}}, "limits.sql_max_rows"), ({**NODE, "limits": {"sql_max_seconds": 0}}, "limits.sql_max_seconds"), ({**NODE, "limits": {"concurrent_queries": 500}}, "limits.concurrent_queries"),
    ({**NODE, "web": {"allowed_hosts": ["*"]}}, "web.allowed_hosts"), ({**NODE, "web": {"trusted_proxies": ["*"]}}, "web.trusted_proxies"), ({**NODE, "web": {"tls_cert": "/x"}}, "web.tls_cert"), ({**NODE, "web": []}, "web"),
    ('{"clickhouse": {"nodes": ["a"]}, "clickhouse": {"nodes": ["b"]}}', "twice"), ("{oops", "line 1"), ("[]", "one JSON object")])
def test_bad_settings(files, data, names):
    with pytest.raises(config.ConfigError, match=re.escape(names)):
        files(data)


def test_secrets(files):
    s = files(NODE, {"monitor_user": "monitor", "monitor_password": "very-secret"})
    assert s.monitor_password == "very-secret" and "very-secret" not in repr(s)
    for data in ({"clickhouse": {"nodes": ["a"], "password": "very-secret"}}, {**NODE, "monitor_password": "very-secret"}, {**NODE, "web": {"api_token": "very-secret"}}):
        with pytest.raises(config.ConfigError, match="belong in secret.json") as e:
            files(data)
        assert "very-secret" not in str(e.value)
    for secret in ({"monitor_user": "x"}, {"monitor_user": "x", "monitor_password": 5}, {"other": "very-secret"}, '{"monitor_password": "very-secret'):
        with pytest.raises(config.ConfigError) as e:
            files(NODE, secret)
        assert "very-secret" not in str(e.value)
    for mode in (0o404, 0o644, 0o402):
        with pytest.raises(config.ConfigError, match="everybody"):
            files(NODE, {}, mode)
    files(NODE, {}, 0o440)
    with pytest.raises(config.ConfigError, match="secret.json"):
        config.load(str(HERE / "config.json.example"), "/nowhere/secret.json", True)


# ---- load budget ----

class Slow(FakeClickHouse):
    """Counts how many queries run at the same time."""
    now = most = 0

    async def answer(self, request):
        self.now += 1
        self.most = max(self.most, self.now)
        await asyncio.sleep(0.01)
        self.now -= 1
        return self(request)


def with_clickhouse(work, server=None, **settings):
    async def main():
        fake = server or Slow()
        ch = ClickHouse(config.Settings(nodes=("n1", "n2"), **settings), httpx.MockTransport(fake.answer))
        try:
            return await work(ch, fake)
        finally:
            await ch.close()
    return asyncio.run(main())


ME = Login("admin", "right-password")


def test_single_flight_and_cache():
    async def work(ch, fake):
        await asyncio.gather(*(ch.panel(ME, "SELECT 1", "n1") for _ in range(50)))
        await ch.panel(ME, "SELECT 1", "n1")
        assert len(fake.sent) == 1
        await ch.panel(ME, "SELECT 1", "n2")
        await ch.panel(ME, "SELECT 1", "n1", {"a": 1})
        assert len(fake.sent) == 3
        ch.cache.clear("admin")
        await ch.panel(ME, "SELECT 1", "n1")
        assert len(fake.sent) == 4
        await ch.panel(ME, "SELECT 2", "n1", ttl=0.01)
        await asyncio.sleep(0.02)
        await ch.panel(ME, "SELECT 2", "n1", ttl=0.01)
        assert len(fake.sent) == 6
    with_clickhouse(work)


def test_cache_never_crosses_users():
    async def work(ch, fake):
        await ch.panel(ME, "SELECT 1", "n1")
        for other in (Login("other", "x"), Login("app", "right-password")):
            with pytest.raises(ClickHouseError):
                await ch.panel(other, "SELECT 1", "n1")
    with_clickhouse(work)


def test_an_answer_from_before_a_change_is_not_stored():
    async def work(ch, fake):
        old = asyncio.ensure_future(ch.panel(ME, "SELECT 1", "n1"))
        await asyncio.sleep(0.002)
        ch.cache.clear("admin")
        await ch.panel(ME, "SELECT 1", "n1")
        await old
        assert len(fake.sent) == 2
    with_clickhouse(work)


def test_a_viewer_who_leaves_does_not_stop_the_others():
    async def work(ch, fake):
        first, second = (asyncio.ensure_future(ch.panel(ME, "SELECT 1", "n1")) for _ in range(2))
        await asyncio.sleep(0.002)
        first.cancel()
        assert (await second).columns and len(fake.sent) == 1
    with_clickhouse(work)


def test_errors_do_not_cause_a_storm():
    async def work(ch, fake):
        fake.replies["bad"] = "Code: 1. DB::Exception: no. (SOMETHING)"
        for _ in range(10):
            with pytest.raises(ClickHouseError):
                await ch.panel(ME, "SELECT bad", "n1")
        assert len(fake.sent) == 1
    with_clickhouse(work)


def test_concurrency_limit_and_bounded_cache():
    async def work(ch, fake):
        fake.replies["big"] = [{"x": "y" * 20000}] * 2
        await asyncio.gather(*(ch.panel(ME, "SELECT big %d" % i, "n1") for i in range(60)))
        assert fake.most <= 3 and len(fake.sent) == 60
        assert ch.cache.size <= 1 << 20 and 0 < len(ch.cache.items) < 60 and not ch.cache.flights
    with_clickhouse(work, concurrent_queries=3, cache_mb=1)


def test_the_console_never_raises_a_limit_of_the_user():
    async def work(ch, fake):
        fake.replies["currentUser()"] = [{"user": "admin", "version": "1", "readonly": 2, "max_memory_usage": "1000", "max_threads": "auto(1)", "max_execution_time": "0"}]
        login = Login("admin", "right-password")
        await ch.adapt(login)
        await ch.panel(login, "SELECT 1", "n1")
        sent = fake.sent[-1][2]
        assert (sent["max_memory_usage"], sent["max_threads"], sent["max_execution_time"]) == ("1000", "1", "10")
    with_clickhouse(work)


PAGES = ["/", "/metrics", "/metrics?hours=168", *("/queries?view=" + v for v, _ in read.VIEWS), "/pattern?hash=1", "/query?id=x", "/errors", "/storage", "/storage?view=unused", "/storage?view=detached", "/merges", "/replication", "/keeper", "/objects",
         "/backups", "/users", "/users?view=grants", "/users?view=limits", "/users?view=activity", "/users?view=add", "/server", "/server?view=server", "/server?view=tables", "/server?view=session", "/recovery", "/table?database=app&table=t",
         "/table?database=app&table=t&view=parts", "/table?database=app&table=t&view=change", "/search?q=ab", "/suggest?kind=tables&q=a", "/suggest?kind=columns&database=a&table=t", "/suggest?kind=partitions&database=a&table=t", "/suggest/sql"]


@pytest.mark.parametrize("url", PAGES)
def test_every_page_query_is_limited(make, server, url):
    server.replies["AS partition_key"] = TABLE
    b = make(*ALL)
    b.login()
    server.sent.clear()
    assert b.get(url).status_code in (200, 404)
    assert server.sent
    for _, sql, params in server.sent:
        assert params["max_execution_time"] == "10" and params["max_threads"] == "2" and params["priority"] == "10" and int(params["max_memory_usage"]) == 512 << 20 and params["max_result_rows"] == "10000"
        assert params["log_comment"].startswith("console:panel:") and params["query_id"].startswith("console-panel-")
        assert re.match(r"\s*(SELECT|SHOW)", sql)
        if re.search(r"system\.(query_log|part_log|metric_log|backup_log)", sql):
            assert re.search(r"event_date (>=?|BETWEEN)", sql), sql
        if "query_log" in sql:
            assert url != "/" and ("LIMIT" in sql or "GROUP BY" in sql or "SELECT DISTINCT" in sql or "HAVING" in sql)
    before = len(server.sent)
    b.get(url)
    assert len(server.sent) == before        # the second viewer costs nothing


def test_twenty_viewers_cost_as_much_as_one(make, server):
    b = make()
    b.login()
    server.sent.clear()
    b.read("/")
    one = len(server.sent)
    for _ in range(19):
        other = Browser(TestClient(b.http.app, base_url="http://localhost"))
        other.http.portal = b.http.portal
        other.login()
        server.sent = [x for x in server.sent if "currentUser()" not in x[1] and x[1] != "SELECT 1"]
        other.read("/")
    assert len(server.sent) == one <= 4 * 2


def test_monitor_account_only_for_plain_numbers(make, server):
    server.others = {httpx.BasicAuth("watch", "very-secret")._auth_header}
    seen = []
    inner = server.__class__.__call__

    class Spy(FakeClickHouse):
        def __call__(self, request):
            seen.append((request.headers["authorization"] in server.others, request.content.decode()))
            return inner(server, request)
    b = make(*ALL, monitor_user="watch", monitor_password="very-secret")
    b.http.app.state.ch.http._transport.handler = Spy()
    b.login()
    for url in PAGES:
        b.get(url)
    used = [sql for watch, sql in seen if watch]
    assert used and not any(re.search(r"query_log|processes|system\.users|grants|create_table_query|\bquery\b|error_message|FROM app", sql) for sql in used)
    assert "very-secret" not in b.read("/flags") and "in use" in b.read("/flags")


def test_a_broken_monitor_account_is_skipped(make, server, capsys):
    b = make(monitor_user="watch", monitor_password="wrong-secret")
    b.login()
    assert "2 of 2 nodes up" in b.read("/")
    log = capsys.readouterr().out
    assert "monitor account cannot be used" in log and "wrong-secret" not in log


def test_refresh_does_not_keep_the_session(make):
    b = make()
    b.login()
    session = next(iter(b.http.app.state.sessions.all.values()))
    session.used -= 100
    then = session.used
    b.get("/?refresh=1")
    assert session.used == then
    b.http.cookies.clear()
    assert b.http.get("/?refresh=1").status_code == b.http.get("/suggest?kind=tables").status_code == 401


def test_sessions_are_bounded():
    store = Sessions(100, 100, 3)
    keys = [store.add(Session(ME)) for _ in range(5)]
    assert len(store.all) == 3 and not store.get(keys[0]) and store.get(keys[4])


def test_stuck_replication_queue(make, server):
    memory = {}
    seen = [health.stuck_for(memory, "n", q, True, t) for t, q in ((0, 100), (60, 100), (130, 101), (140, 90), (200, 95))]
    assert seen == [0, 60, 130, 0, 60] and health.stuck_for(memory, "n", 90, False, 300) is None and not memory
    row = {"Uptime": 6000, "ReplicasSumQueueSize": 500, "BackgroundMergesAndMutationsPoolTask": 28, "BackgroundMergesAndMutationsPoolSize": 28, "ReplicatedFetch": 0, "background_merges_mutations_concurrency_ratio": 2, "obsolete": 1}
    server.replies["AS version, CAST("] = [{"version": "1", "n": row}]
    b = make()
    b.login()
    page = b.read("/")
    assert "500 replication tasks wait" in page and "concurrency_ratio is above 1" in page and "1 settings are obsolete" in page
    ch = b.http.app.state.ch
    ch.stuck = {n: (time.time() - 300, 500) for n in ("n1", "n2")}
    ch.cache.clear()
    assert "The replication queue is stuck" in b.read("/")


def test_kill_without_a_match_is_not_a_failure(make, server):
    """ClickHouse 26.12 answers with an error on every node where the query does not run."""
    server.replies["KILL QUERY"] = "Code: 847. DB::Exception: No query to kill. (NOTHING_TO_KILL)"
    b = make("operations")
    b.login()
    _, done = b.change("/operations/kill", node="n1", query_id="abc")
    assert "Executed" in done.text and "Nothing to stop on this node" in done.text and "Not everything" not in done.text


# ---- charts ----

def test_chart():
    g = charts.line("<b>", [0, 60, 120, 600, 660], {"<n>": [1, 2, None, 4, 5]}, lambda v: "%d" % v)
    assert g["svg"].count("M") == 2 and "<b>" not in g["svg"] and "&lt;b&gt;" in g["svg"] and g["rows"][0]["highest"] == "5"
    assert not charts.line("x", [0, 60], {"n": [None, None]}, str)["svg"]
    for top in (0, 0.003, 0.07, 1, 3, 99, 101, 12345678, 10**15):
        assert charts.nice(top) >= top and charts.nice_bytes(top) >= top


# ---- sessions ----

def test_session_expiry(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    store = Sessions(100, 250)
    key = store.add(Session(Login("u", "p")))
    now[0] += 90
    assert store.get(key)
    now[0] += 90
    assert store.get(key, touch=False)      # an automatic refresh does not count
    now[0] += 20
    assert not store.get(key)
    key = store.add(Session(Login("u", "p")))
    for _ in range(3):
        now[0] += 80
        assert store.get(key)
    now[0] += 20
    assert not store.get(key)               # the longest time counts although it was used


def test_action_only_once_and_not_forever(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    s = Session(Login("u", "secret-password"))
    assert "secret-password" not in repr(s)
    first, second = (s.propose(Action("t", "users", [], "/")) for _ in range(2))
    assert s.take(first) and not s.take(first)
    now[0] += 601
    assert not s.peek(second) and not s.take(second)


def test_throttle(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    t = Throttle(2, 300)
    t.fail("a")
    t.fail("a")
    assert t.blocked("a") and not t.blocked("b")
    t.forgive("a")
    assert not t.blocked("a")
    t.fail("a")
    now[0] += 301
    assert not t.blocked("a")


# ---- pages ----

def test_login_needed_and_headers(make):
    b = make()
    answer = b.http.get("/users", follow_redirects=False)
    assert answer.status_code == 303 and answer.headers["location"] == "/login"
    for url in ("/login", "/healthz", "/static/style.css", "/nothing"):
        h = b.http.get(url).headers
        assert "default-src 'none'" in h["content-security-policy"] and "frame-ancestors 'none'" in h["content-security-policy"] and "unsafe" not in h["content-security-policy"] and "script-src 'self';" in h["content-security-policy"]
        assert h["cache-control"] == "no-store" and h["x-content-type-options"] == "nosniff"
    for url in ("/docs", "/redoc", "/openapi.json"):
        assert b.http.get(url).status_code == 404
    assert b.http.get("/login", headers={"host": "evil.example"}).status_code == 400


def test_login_cookie(make):
    b = make(cookie_secure=True)
    b.http.base_url = "https://localhost"
    page = b.http.get("/login")
    token = re.search(r'name="token" value="([^"]+)"', page.text)[1]
    data = {"user": "admin", "password": "right-password", "token": token}
    answer = b.http.post("/login", data=data, headers={"origin": "https://localhost"}, follow_redirects=False)
    cookie = next(c for c in answer.headers.get_list("set-cookie") if c.startswith("__Host-console="))
    assert all(p in cookie for p in ("HttpOnly", "SameSite=strict", "Secure", "Path=/")) and "Domain" not in cookie
    first = b.http.cookies["__Host-console"]
    b.http.post("/login", data={**data, "token": re.search(r'name="token" value="([^"]+)"', make().http.get("/login").text)[1]}, headers={"origin": "https://localhost"})
    assert b.http.cookies["__Host-console"] == first            # wrong login token: no new session


def test_new_session_id_at_login(make):
    b = make()
    b.http.cookies.set("console", "chosen-by-attacker")
    b.http.cookies.clear()
    b.login()
    old = b.http.cookies["console"]
    b.http.app.state.sessions.drop(old)
    b.login()
    assert b.http.cookies["console"] not in ("chosen-by-attacker", old)


def test_logout(make):
    b = make()
    b.login()
    key = b.http.cookies["console"]
    b.post("/logout")
    b.http.cookies.set("console", key)
    assert b.http.get("/", follow_redirects=False).status_code == 303


def test_login_throttle(make, server):
    b = make()
    assert [b.login(password="wrong").status_code for _ in range(6)] == [401] * 5 + [429]
    assert b.login().status_code == 429
    server.down = {"n1", "n2"}
    b = make()
    assert {b.login().status_code for _ in range(7)} == {503}      # an outage locks nobody out


def test_every_post_is_protected():
    routes = [*read.router.routes, *change.router.routes]
    assert len(routes) > 40
    for route in routes:
        if "POST" in (getattr(route, "methods", None) or ()):
            seen, todo = set(), [route.dependant]
            while todo:
                d = todo.pop()
                seen.add(d.call)
                todo += d.dependencies
            assert writer in seen, route.path


def test_csrf_and_origin(make):
    b = make(*ALL)
    b.login()
    url, data = "/users/create-role", {"name": "r", "csrf": b.csrf}
    ok = b.http.post(url, data=data, headers=ORIGIN, follow_redirects=False)
    assert ok.status_code == 303
    for headers, body in (({}, data), ({"origin": "null"}, data), ({"origin": "http://evil.example"}, data), (ORIGIN, {"name": "r"}), (ORIGIN, {**data, "csrf": "x"})):
        assert b.http.post(url, data=body, headers=headers, follow_redirects=False).status_code == 403
    assert b.http.post(ok.headers["location"], data={"csrf": "x"}, headers=ORIGIN).status_code == 403
    assert b.http.post(url, data={**data, "name": "x" * (2 << 20)}, headers=ORIGIN).status_code == 413


FORMS = {"/users/create-role": "users", "/users/create": "users", "/users/drop": "users", "/operations/kill": "operations", "/tables/drop": "tables", "/tables/partition": "tables", "/backups/start": "backups",
         "/sql": "sql_read", "/sql/csv": "sql_read", "/sql/write": "sql_write", "/sql/explain": "sql_read", "/users/profile": "users", "/operations/system": "operations", "/tables/materialize": "tables", "/tables/comment": "tables", "/backups/cancel": "backups",
         "/recovery/drop": "recovery", "/recovery/restore": "recovery"}


def test_disabled_features(make, server):
    b = make()
    b.login()
    for url in FORMS:
        assert b.post(url).status_code == 404, url
    assert b.get("/sql").status_code == b.get("/operations").status_code == b.get("/recovery").status_code == 404
    menu = b.get("/flags").text
    assert 'href="/sql"' not in menu and 'href="/operations"' not in menu
    for keep in ALL:                                        # one flag opens only its own routes
        b = make(keep)
        b.login()
        for url, key in FORMS.items():
            assert (b.post(url).status_code == 404) == (key != keep), (url, keep)


def test_read_only_wins(make):
    b = make(*ALL, read_only=True)
    b.login()
    assert b.post("/users/create-role", name="r").status_code == 404
    assert b.get("/sql").status_code == 200 and "/sql/write" not in b.get("/sql").text


def test_flag_is_checked_again_at_execution(make, server):
    b = make("users")
    b.login()
    page = b.post("/users/create-role", name="r")
    b.http.app.state.settings = config.Settings(nodes=("n1",), cookie_secure=False)
    assert b.post(page.url.path).status_code == 404
    assert not any("CREATE ROLE" in sql for _, sql, _ in server.sent)


def test_change_runs_once_and_needs_the_name(make, server):
    server.replies["AS partition_key"] = TABLE
    b = make("tables")
    b.login()
    page = b.post("/tables/drop", database="app", table="t")
    assert "DROP TABLE IF EXISTS `app`.`t` SYNC" in page.text and "ON CLUSTER" not in page.text
    assert not any("DROP" in sql for _, sql, _ in server.sent)
    assert "does not match" in b.post(page.url.path, word="T").text
    assert "Executed" in b.post(page.url.path, word="t").text
    assert b.post(page.url.path, word="t").status_code == 404
    assert sum("DROP" in sql for _, sql, _ in server.sent) == 1


def test_on_cluster_outside_replicated_databases(make, server):
    server.replies["AS partition_key"] = [{**TABLE[0], "replicated_db": 0}]
    b = make("tables")
    b.login()
    assert "ON CLUSTER `ch_cluster` SYNC" in b.post("/tables/drop", database="app", table="t").text


def test_partition_runs_once_per_shard(make, server):
    server.replies["AS partition_key"] = TABLE
    b = make("tables")
    b.login()
    b.change("/tables/partition", "t", database="app", table="t", partition="202601")
    assert [h for h, sql, _ in server.sent if "DROP PARTITION" in sql] == ["n1"]
    server.replies["uniqExact(shard_num)"] = [{"n": 2}]
    assert "1 of 2 shards" in b.post("/tables/partition", database="app", table="t", partition="202601").text


def test_xml_user_cannot_be_changed(make, server):
    server.replies["FROM system.users"] = [{"name": "admin", "storage": "users_xml", "auth": ["x"]}]
    b = make("users")
    b.login()
    for url in ("/users/password", "/users/hosts", "/users/password-finish"):
        assert "XML file" in b.post(url, name="admin", hosts="10.0.0.1").text
    assert "XML file" in b.post("/users/drop", name="admin", kind="user").text


def test_generated_password_is_shown_once_and_not_logged(make, server, capsys):
    b = make("users")
    b.login()
    page, done = b.change("/users/create", name="ayse", hosts="10.0.0.0/8", roles=["r"])
    password = re.search(r'class="panel secret">.*?<pre data-copy>([^<]+)</pre>', done.text, re.S)[1]
    log = capsys.readouterr().out
    assert len(password) >= 32 and password not in page.text and password not in log and "right-password" not in log
    assert '"audit": "change"' in log and "[hidden]" in log and not re.search("[0-9A-F]{64}", log)
    assert not any(password in sql for _, sql, _ in server.sent)


def test_failed_step_stops_the_rest(make, server):
    server.replies["GRANT"] = "Code: 497. DB::Exception: Not enough privileges. (ACCESS_DENIED) (version 26.8)"
    b = make("users")
    b.login()
    _, done = b.change("/users/create", name="ayse", hosts="10.0.0.0/8", roles=["r"])
    assert "Not everything was executed" in done.text and "not executed" in done.text and "ACCESS_DENIED" in done.text
    assert not any("DEFAULT ROLE" in sql for _, sql, _ in server.sent)


# ---- SQL page ----

@pytest.mark.parametrize("sql, allowed", [("SELECT 1", True), (" ( select 1)", True), ("with 1 as x select x", True), ("SHOW TABLES", True), ("KILL QUERY WHERE 1", False), ("BACKUP TABLE a TO S3(x)", False),
                                          ("/* */ KILL QUERY WHERE 1", False), ("-- SELECT\nKILL QUERY WHERE 1", False), ("SELECTED", False), ("", False)])
def test_read_statements(sql, allowed):
    assert bool(change.READS.match(sql)) == allowed


@pytest.mark.parametrize("readonly, sent, missing", [(0, {"readonly": "1", "limit": "1001", "max_execution_time": "60"}, []), (2, {"limit": "1001", "max_execution_time": "60"}, ["readonly"]),
                                                     (1, {}, ["readonly", "limit", "max_execution_time", "log_comment", "max_threads"])])
def test_read_settings(make, server, readonly, sent, missing):
    server.readonly = readonly
    b = make("sql_read")
    b.login()
    b.post("/sql", sql="SELECT 1")
    params = server.sent[-1][2]
    assert sent.items() <= params.items() and not set(missing) & set(params)


def test_sql_escaping_limit_and_log(make, server, capsys):
    server.replies["FROM evil"] = [{"<b>name</b>": "<script>alert(1)</script>"}] * 1001
    b = make("sql_read", "sql_write")
    b.login()
    page = b.post("/sql", sql="SELECT * FROM evil WHERE p = 'top-secret'").text
    assert "<script>" not in page and "<b>name" not in page and "&lt;script&gt;" in page and "Only the first 1000" in page and page.count("&lt;script&gt;") == 1000
    shown, _ = b.change("/sql/write", sql="ALTER USER x IDENTIFIED BY 'top-secret'")
    assert "top-secret" in shown.text
    assert b.post("/sql/write", sql="DROP TABLE a").text.count("EXECUTE") >= 1
    log = capsys.readouterr().out
    assert "top-secret" not in log and "sha256" in log and "console-" in log


def test_errors_stay_inside_their_panel(make, server):
    server.replies["FROM system.replicas"] = "Code: 497. DB::Exception: <i>Not enough privileges</i>. (ACCESS_DENIED) (version 26.8)"
    b = make()
    b.login()
    for url in ("/", "/replication", "/queries", "/storage", "/objects", "/keeper", "/server", "/merges", "/backups", "/users", "/errors"):
        page = b.get(url)
        assert page.status_code == 200 and "<i>" not in page.text and "<script>" not in page.text, url
    assert "Disk is 90 % used" in b.read("/")
    server.replies["AS version, CAST("] = server.replies["FROM system.replicas"]
    b = make()
    b.login()
    assert "You do not have the rights" in b.read("/") and "2 of 2 nodes up" in b.read("/")


def test_dead_node_and_failover(make, server):
    b = make("sql_read", "users")
    b.login()
    server.down = {"n1"}
    assert "Down" in b.get("/").text and "1 of 2 nodes up" in b.get("/").text
    assert b.post("/sql", sql="SELECT 1").status_code == 200 and server.sent[-1][0] == "n2"
    assert "Not reachable" in b.post("/sql", sql="SELECT 1", node="n1").text
    assert b.post("/sql", sql="SELECT 1", node="http://evil").status_code == 400


def test_no_second_try_after_a_lost_answer(make, server):
    b = make("users")
    b.login()
    page = b.post("/users/create-role", name="r")
    inner, calls = b.http.app.state.ch.http._transport.handler, []

    def lost(request):
        if b"CREATE ROLE" in request.content:
            calls.append(request.url.host)
            raise httpx.ReadTimeout("slow", request=request)
        return inner(request)
    b.http.app.state.ch.http._transport.handler = lost
    done = b.post(page.url.path)
    assert calls == ["n1"] and "may have been executed" in done.text


def test_large_result_is_cut(make, server):
    server.replies["FROM big"] = [{"x": "y" * 1000}] * 2000
    b = make("sql_read", max_response_mb=1)
    b.login()
    assert "larger than 1 MB" in b.post("/sql", sql="SELECT * FROM big").text


def test_csv_is_passed_on(make, server):
    server.replies["FROM big"] = [{"x": "y" * 1000}] * 2000
    b = make("sql_read", max_response_mb=1)
    b.login()
    answer = b.post("/sql/csv", sql="SELECT * FROM big")
    assert answer.status_code == 200 and len(answer.content) > 2 * 10**6 and "attachment" in answer.headers["content-disposition"] and server.sent[-1][2]["limit"] == "100000"
    server.replies["FROM broken"] = "Code: 60. DB::Exception: Unknown table. (UNKNOWN_TABLE)"
    assert "Unknown table" in b.post("/sql/csv", sql="SELECT * FROM broken").text


def test_sql_tools_and_history(make, server):
    server.replies["formatQuery"] = [{"q": "SELECT\n    1"}]
    server.replies["EXPLAIN ESTIMATE"] = [{"database": "app", "rows": 5}]
    b = make("sql_read")
    b.login()
    assert "SELECT\n    1" in b.post("/sql/format", sql="select 1").text
    assert "was not run" in b.post("/sql/estimate", sql="SELECT 1").text and server.sent[-1][1] == "EXPLAIN ESTIMATE SELECT 1" and server.sent[-1][2]["readonly"] == "1"
    assert b.post("/sql/explain", sql="SHOW TABLES").status_code == 400
    page = b.post("/sql", sql="SELECT 'mine'").text
    key = re.search(r'recent=(\w+)', page)[1]
    assert "SELECT &#39;mine&#39;</textarea>" in b.read("/sql", recent=key)
    other = make("sql_read")
    other.login()
    assert "mine" not in other.read("/sql") and "mine" not in other.read("/sql", recent=key)


def test_cancel_only_own_running_queries(make, server):
    b = make("sql_read")
    b.login()
    assert b.post("/sql/cancel", run="console-" + "a" * 24).status_code == 404
    session = next(iter(b.http.app.state.sessions.all.values()))
    session.runs["console-" + "a" * 24] = "n2"
    server.sent.clear()
    assert b.post("/sql/cancel", run="console-" + "a" * 24).status_code == 200
    assert [(h, q) for h, q, _ in server.sent] == [("n2", "KILL QUERY WHERE query_id = 'console-%s' ASYNC" % ("a" * 24))]


# ---- suggestions and search ----

def test_suggestions(make, server):
    server.replies["SELECT database, name, engine FROM system.tables"] = [{"database": d, "name": n, "engine": "Log"} for d, n in (("app", "events"), ("app", "old_events"), ("web", "events"))]
    b = make()
    b.login()
    values = lambda **q: [(x["value"], x.get("database")) for x in b.get("/suggest", **q).json()["items"]]
    assert values(kind="tables", q="EV") == [("events", "app"), ("events", "web"), ("old_events", "app")] and values(kind="tables", q="ev", database="web") == [("events", "web")]
    assert values(kind="nodes") == [("n1", None), ("n2", None)] and values(kind="nothing") == values(kind="columns") == []
    assert sum("system.tables" in q for _, q, _ in server.sent) == 1        # typing is served from one cached list
    found = b.get("/search", q="events", json="1").json()["items"]
    assert {"group": "Tables", "text": "app.events", "url": "/table?database=app&table=events"} in found
    assert "/storage" in b.read("/search", q="stor") and "/operations" not in b.read("/search", q="oper")
    assert str(b.get("/search", q="keeper", go="1").url).endswith("/keeper")
    server.replies["FROM system.users"] = "Code: 497. DB::Exception: no. (ACCESS_DENIED)"
    assert b.get("/suggest", kind="users").json()["items"] == []


@pytest.mark.parametrize("query, ok", [({"from": "2026-12-01T10:00", "to": "2026-12-01T12:00"}, True), ({"from": "2026-12-01T10:00", "to": "2026-12-01T09:00"}, False), ({"from": "2026-11-01T10:00", "to": "2026-12-01T09:00"}, False),
                                       ({"from": "x'"}, False), ({"hours": "9999"}, True)])
def test_period(make, server, query, ok):
    b = make()
    b.login()
    assert (b.get("/queries", view="slow", **query).status_code == 200) == ok
    if ok and "from" in query:
        assert "event_time BETWEEN toDateTime('2026-12-01 10:00:00') AND toDateTime('2026-12-01 12:00:00')" in server.sent[-1][1]


# ---- new operations ----

def test_system_commands(make, server):
    b = make("operations")
    b.login()
    b.change("/operations/system", command="drop_mark", node="n1")
    assert server.sent[-1][:2] == ("n1", "SYSTEM DROP MARK CACHE")
    b.change("/operations/system", command="reload_dictionary", node="n2", database="a", name="d`")
    assert server.sent[-1][:2] == ("n2", "SYSTEM RELOAD DICTIONARY `a`.`d\\``")
    for bad in ("shutdown", "SHUTDOWN", "", "kill"):
        assert b.post("/operations/system", command=bad, node="n1").status_code == 400
    assert not any(re.search("SHUTDOWN|SYSTEM KILL", x[0]) for x in gen.COMMANDS.values())
    b.change("/operations/merges", action="stop", work="TTL MERGES", node="n1")
    assert server.sent[-1][1] == "SYSTEM STOP TTL MERGES"
    assert b.post("/operations/merges", action="stop", work="LISTEN", node="n1").status_code == 400


def test_partition_actions(make, server):
    server.replies["AS partition_key"] = TABLE
    b = make("tables")
    b.login()
    given = {"database": "app", "table": "t", "partition": "202601"}
    b.change("/tables/partition", "t", action="detach", **given)
    assert server.sent[-1][1] == "ALTER TABLE `app`.`t` DETACH PARTITION ID '202601'"
    b.change("/tables/partition", action="attach", node="n2", **given)
    assert server.sent[-1][:2] == ("n2", "ALTER TABLE `app`.`t` ATTACH PARTITION ID '202601'")
    assert b.post("/tables/partition", action="x", **given).status_code == 400
    b.change("/tables/materialize", what="index:i`", database="app", table="t")
    assert server.sent[-1][1] == "ALTER TABLE `app`.`t` MATERIALIZE INDEX `i\\``"
    b.change("/tables/comment", column="", comment="it's", database="app", table="t")
    assert server.sent[-1][1] == "ALTER TABLE `app`.`t` MODIFY COMMENT 'it\\'s'"


REPLICA = {"database": "app", "table": "t", "replica_name": "replica-1", "replica_path": "/t/replicas/replica-1", "zookeeper_path": "/t", "is_readonly": 1, "zookeeper_exception": "", "replica_is_active": {"replica-1": 1, "replica-3": 0}}


def test_restore_replica_checks_first(make, server):
    server.replies.update({"AS partition_key": TABLE, "FROM system.zookeeper WHERE": [], "zookeeper_connection": [{"1": 1}], "replica_is_active FROM": [REPLICA]})
    b = make("recovery")
    b.login()
    given = {"database": "app", "table": "t", "node": "n1"}
    page = b.post("/recovery/restore", **given)
    assert "SYSTEM RESTORE REPLICA `app`.`t`" in page.text and "Ask the person responsible" in page.text and 'name="word"' in page.text
    server.replies["FROM system.zookeeper WHERE"] = [{"1": 1}]
    assert "still exists in Keeper" in b.post("/recovery/restore", **given).text
    server.replies["zookeeper_connection"] = []
    assert "no connection to Keeper" in b.post("/recovery/restore", **given).text
    server.replies["replica_is_active FROM"] = [{**REPLICA, "is_readonly": 0}]
    assert "not read-only" in b.post("/recovery/restore", **given).text
    assert not any("RESTORE REPLICA" in q for _, q, _ in server.sent)


def test_drop_replica_checks_first(make, server):
    server.replies.update({"AS partition_key": TABLE, "replica_is_active FROM": [REPLICA], "getMacro('replica')": [{"r": "replica-1", "s": "01"}], "engine = 'Replicated'": [{"1": 1}]})
    b = make("recovery")
    b.login()
    given = {"database": "app", "node": "n1"}
    page = b.post("/recovery/drop", replica="replica-3", **given)
    assert "SYSTEM DROP REPLICA &#39;replica-3&#39; FROM DATABASE `app`" in page.text and "SYSTEM DROP DATABASE REPLICA &#39;01|replica-3&#39; FROM DATABASE `app`" in page.text
    assert "itself is this replica" in b.post("/recovery/drop", replica="replica-1", **given).text
    assert "No replicated table" in b.post("/recovery/drop", replica="replica-9", **given).text
    assert b.post("/recovery/drop", replica="x' FROM", **given).status_code == 400
    server.replies["replica_is_active FROM"] = [{**REPLICA, "replica_is_active": {"replica-1": 1, "replica-3": 1}}]
    assert "is active for 1 tables" in b.post("/recovery/drop", replica="replica-3", **given).text
    server.replies["replica_is_active FROM"] = [REPLICA]
    server.replies["getMacro('replica')"] = [{"r": "replica-3", "s": "01"}]
    assert "Repair it instead" in b.post("/recovery/drop", replica="replica-3", **given).text
    assert not any("DROP REPLICA" in q for _, q, _ in server.sent)


def test_pages_work_without_javascript_and_have_no_inline_script(make, server):
    server.replies["AS partition_key"] = TABLE
    b = make(*ALL)
    b.login()
    for url in PAGES:
        if url.startswith("/suggest"):
            continue
        page = b.get(url).text
        assert not re.search(r"<script(?! src=)|\son\w+=|style=|javascript:|https?://", page), url
        for form in re.findall(r"<form.*?</form>", page, re.S):
            assert "<button" in form or 'role="search"' in form, url
            assert 'method="get"' in form or 'name="csrf"' in form, url
