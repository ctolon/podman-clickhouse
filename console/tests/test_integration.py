"""Runs against a real cluster, only when CONSOLE_TEST_NODES is set. Creates the database console_test and users console_*, and removes them.
  CONSOLE_TEST_NODES=10.0.0.11,10.0.0.12 CONSOLE_TEST_PASSWORD=... CONSOLE_TEST_BACKUP=1 pytest tests/test_integration.py"""
import os
import re
import time

import pytest
from conftest import ALL, Browser
from fastapi.testclient import TestClient

from app.clickhouse import ClickHouseError, Login
from app.config import Settings
from app.main import create_app
from app.sqlgen import COMMANDS, WORK

NODES = tuple(n for n in os.environ.get("CONSOLE_TEST_NODES", "").split(",") if n)
pytestmark = pytest.mark.skipif(not NODES, reason="CONSOLE_TEST_NODES is not set")
DB, RESTORED = "console_test", "console_test_restored"
T = {"database": DB, "table": "events"}


def text(answer):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", answer.text))


@pytest.fixture(scope="module")
def open_browser():
    s = Settings(nodes=NODES, port=int(os.environ.get("CONSOLE_TEST_PORT", 8123)), cluster=os.environ.get("CONSOLE_TEST_CLUSTER", "ch_cluster"), cookie_secure=False, flags=ALL)
    with TestClient(create_app(s), base_url="http://localhost") as first:
        def build(user, password):
            b = Browser(TestClient(first.app, base_url="http://localhost"))
            b.http.portal = first.portal        # one event loop for all browsers
            b.answer = b.login(user, password)
            return b
        yield build


def run(b, sql, **more):
    _, done = b.change("/sql/write", word="EXECUTE", sql=sql, **more)
    assert "Executed" in done.text, text(done)
    return done


def value(b, sql, node=""):
    answer = b.post("/sql/csv", sql=sql, node=node)
    assert answer.status_code == 200, text(answer)
    return answer.text.split("\n", 1)[1].strip().strip('"')


def clean(b):
    for sql in ["DROP DATABASE IF EXISTS %s ON CLUSTER ch_cluster SYNC" % d for d in (DB, RESTORED, DB + "_plain")] + ["DROP SETTINGS PROFILE IF EXISTS console_s",
            "DROP USER IF EXISTS console_u", "DROP QUOTA IF EXISTS console_q", "DROP ROLE IF EXISTS console_r, console_r2"]:
        run(b, sql)


@pytest.fixture(scope="module")
def admin(open_browser):
    b = open_browser("admin", os.environ["CONSOLE_TEST_PASSWORD"])
    assert b.answer.headers["location"] == "/", b.answer.text
    clean(b)
    run(b, "CREATE DATABASE %s ON CLUSTER ch_cluster ENGINE = Replicated('/clickhouse/databases/%s', '{shard}', '{replica}')" % (DB, DB))
    run(b, "CREATE TABLE %s.events (day Date, id UInt64, note String) ENGINE = ReplicatedMergeTree PARTITION BY toYYYYMM(day) ORDER BY id" % DB)
    run(b, "INSERT INTO %s.events SELECT toDate('2026-01-01') + number %% 90, number, '<script>alert(1)</script>' FROM numbers(900)" % DB)
    yield b
    clean(b)


def ok(b, url, word=None, **data):
    shown, done = b.change(url, word, **data)
    assert "Executed" in done.text, text(done)
    return done


PAGES = ["/", "/metrics", "/metrics?hours=24", *("/queries?hours=24&view=" + v for v in ("running", "patterns", "slow", "failed", "memory", "read", "recent", "users", "tables")), "/queries?view=recent&user=admin&text=SELECT", "/errors",
         "/storage", "/storage?system=1", "/storage?view=unused", "/storage?view=detached", "/storage?database=system", "/merges", "/replication", "/keeper", "/objects", "/backups", "/users", "/users?view=grants", "/users?view=limits",
         "/users?view=activity", "/users?view=add", "/user?name=admin", "/server", "/server?view=server", "/server?view=tables", "/server?view=session", "/recovery", "/operations", "/flags", "/sql", "/search?q=events",
         "/table?database=system&table=query_log", *("/table?database=console_test&table=events&view=" + v for v in ("columns", "parts", "definition", "change"))]


@pytest.mark.parametrize("url", PAGES)
def test_read_pages(admin, url):
    answer = admin.get(url)
    assert answer.status_code == 200, text(answer)
    problems = [p for p in re.findall(r'class="alert bad"[^>]*>([^<]*)', answer.text) if "Not reachable" not in p]
    assert not problems


def test_query_detail(admin):
    admin.post("/sql", sql="SELECT 'find me', 42")
    for _ in range(15):
        admin.http.app.state.ch.cache.clear()       # a person waits up to a minute here
        found = re.search(r"/query\?id=(console-\w+)", admin.get("/queries", view="recent", text="SELECT 'find me', 42").text)
        if found:
            break
        time.sleep(2)
    assert "find me" in admin.get("/query", id=found[1]).text


def test_sql(admin):
    page = admin.post("/sql", sql="SELECT note, NULL AS n, [1, 2] AS a FROM %s.events LIMIT 1" % DB)
    assert "&lt;script&gt;" in page.text and "<script>" not in page.text and "NULL" in page.text and "[1, 2]" in page.text
    assert "Only the first 1000 rows" in admin.post("/sql", sql="SELECT number FROM numbers(5000)").text
    assert value(admin, "SELECT count() FROM (SELECT number FROM numbers(300000))") == "300000"
    for sql in ("BACKUP TABLE %s.events TO S3(backup_s3, 'manual-no')" % DB, "KILL QUERY WHERE 1", "/* x */ KILL QUERY WHERE 1", "DROP TABLE %s.events" % DB, "SELECT 1 SETTINGS readonly = 0",
                "SELECT * FROM url('http://127.0.0.1:8123/ping', 'LineAsString')", "SELECT 1; SELECT 2", "WITH 1 AS x INSERT INTO %s.events (id) SELECT x" % DB):
        assert admin.post("/sql", sql=sql).status_code == 400, sql
    assert "SHOW" in admin.post("/sql", sql="SHOW GRANTS").text


def test_users(admin, open_browser):
    ok(admin, "/users/create-role", name="console_r", remote="1")
    ok(admin, "/users/create-role", name="console_r2")
    ok(admin, "/users/grant", name="console_r", database=DB, privileges=["SELECT", "SHOW"])
    done = ok(admin, "/users/create", name="console_u", hosts="0.0.0.0/1 128.0.0.0/1", roles=["console_r"], until="2030-01-01")
    first = re.search(r'class="panel secret">.*?<pre data-copy>([^<]+)</pre>', done.text, re.S)[1]
    assert first not in admin.get("/user", name="console_u").text
    person = open_browser("console_u", first)
    assert person.answer.status_code == 303
    assert value(person, "SELECT count() FROM %s.events" % DB) == "900"
    assert person.get("/").status_code == person.get("/replication").status_code == person.get("/users").status_code == 200
    assert "ACCESS_DENIED" in text(person.change("/tables/drop", "events", **T)[1])

    ok(admin, "/users/policy", name="console_p", condition="id < 10", role="console_r", **T)
    assert value(person, "SELECT count() FROM %s.events" % DB) == "10"
    assert value(admin, "SELECT count() FROM %s.events" % DB) == "900"
    ok(admin, "/users/policy", name="console_p2", condition="id < 5", role="console_r2", **T)
    assert value(person, "SELECT count() FROM %s.events" % DB) == "10"     # the second policy must not open the table for the first role
    for name in ("console_p", "console_p2", "console_p_others"):
        ok(admin, "/users/drop", name, kind="row policy", name=name, **T)

    ok(admin, "/users/quota", name="console_q", role="console_r", hours="1", queries="100000")
    assert "console_q" in admin.get("/users", view="limits").text
    ok(admin, "/users/drop", "console_q", kind="quota", name="console_q")

    second = "a-second-long-password"
    ok(admin, "/users/password", name="console_u", mode="add", password=second)
    assert open_browser("console_u", first).answer.status_code == open_browser("console_u", second).answer.status_code == 303
    ok(admin, "/users/password-finish", "console_u", name="console_u")
    assert open_browser("console_u", first).answer.status_code == 401
    assert open_browser("console_u", second).answer.status_code == 303
    ok(admin, "/users/grant-role", kind="user", name="console_u", role="console_r2")
    assert open_browser("console_u", second).get("/user", name="console_u").status_code in (200, 400)
    ok(admin, "/users/revoke-role", kind="user", name="console_u", role="console_r2")
    ok(admin, "/users/revoke-row", kind="role", name="console_r", access="SELECT", database=DB)
    person = open_browser("console_u", second)
    assert "ACCESS_DENIED" in text(person.post("/sql", sql="SELECT count() FROM %s.events" % DB))
    ok(admin, "/users/hosts", name="console_u", hosts="192.0.2.1")
    assert open_browser("console_u", second).answer.status_code == 401
    ok(admin, "/users/drop", "console_u", kind="user", name="console_u")
    ok(admin, "/users/drop", "console_r", kind="role", name="console_r")
    assert "XML file" in text(admin.post("/users/password", name="admin"))


def test_settings_profile(admin):
    ok(admin, "/users/create-role", name="console_r")
    ok(admin, "/users/profile", name="console_s", parent="", role="", setting=["max_threads", "max_execution_time", "", ""], value=["2", "30", "", ""], low=["", "", "", ""], high=["4", "", "", ""], rule=["", "CONST", "", ""])
    page = text(admin.get("/users", view="limits"))
    assert "max_threads = 2 MAX 4" in page and "max_execution_time = 30 CONST" in page
    ok(admin, "/users/profile-setting", name="console_s", action="set", setting="max_threads", value="3", low="1", high="5", rule="")
    ok(admin, "/users/profile-setting", name="console_s", action="remove", setting="max_execution_time")
    page = text(admin.get("/users", view="limits"))
    assert "max_threads = 3 MIN 1 MAX 5" in page and "max_execution_time" not in page.partition("console_s")[2].partition("users_xml")[0]
    ok(admin, "/users/role-profile", name="console_r", profile="console_s")
    assert "console_s" in text(admin.get("/role", name="console_r"))
    ok(admin, "/users/drop", "console_s", kind="settings profile", name="console_s")
    ok(admin, "/users/drop", "console_r", kind="role", name="console_r")
    assert "XML" in text(admin.post("/users/profile-setting", name="default", action="remove", setting="max_threads"))


def test_sql_tools(admin):
    assert "SELECT 1\nFROM a\nWHERE x = 1" in admin.post("/sql/format", sql="select 1 from a where x=1").text
    assert "ReadFromMergeTree" in admin.post("/sql/explain", sql="SELECT * FROM %s.events WHERE id = 1" % DB).text
    assert "was not run" in admin.post("/sql/estimate", sql="SELECT * FROM %s.events WHERE id = 1" % DB).text


def test_cancel(admin):
    import threading
    run_id, answer = "console-" + "c" * 24, []
    thread = threading.Thread(target=lambda: answer.append(admin.http.post("/sql", data={"csrf": token, "sql": "SELECT count() FROM numbers(1000000000000) WHERE sipHash64(number) = 1", "run": run_id}, headers={"origin": "http://localhost"})))
    token = admin.csrf
    thread.start()
    time.sleep(2)
    assert "sipHash64" in admin.get("/queries").text
    assert admin.post("/sql/cancel", run=run_id).status_code == 200
    thread.join(20)
    assert "You stopped this query" in answer[0].text


def test_suggestions(admin):
    values = lambda **q: [x["value"] for x in admin.get("/suggest", **q).json()["items"]]
    assert "events" in values(kind="tables", database=DB, q="ev") and values(kind="columns", database=DB, table="events") == ["day", "id", "note"]
    assert values(kind="partitions", database=DB, table="events")[-1] == "202601" and "max_threads" in values(kind="settings", q="max_thr")
    words = admin.get("/suggest/sql").json()
    assert "SELECT" in words["keywords"] and "uniqExact" in words["functions"]


def test_limits_hold(admin):
    """The server itself stops a page query that would cost too much."""
    ch, login = admin.http.app.state.ch, Login("admin", os.environ["CONSOLE_TEST_PASSWORD"])

    async def heavy(sql):
        await ch.adapt(login)
        try:
            return await ch.panel(login, sql, NODES[0])
        except ClickHouseError as e:
            return e.name
    call = lambda sql: admin.http.portal.call(heavy, sql)
    assert call("SELECT number FROM numbers(20000)") == "TOO_MANY_ROWS_OR_BYTES"
    assert call("SELECT length(groupArray(number)) FROM numbers(1000000000)") == "MEMORY_LIMIT_EXCEEDED"
    assert call("SELECT getSetting('max_threads') AS t, getSetting('priority') AS p").rows == [[2, 10]] or call("SELECT toUInt8(getSetting('max_threads'))").rows == [[2]]


def test_operations(admin):
    node = value(admin, "SELECT 1") and NODES[0]
    ok(admin, "/operations/merges", action="stop", node=node, **T)
    ok(admin, "/operations/merges", action="start", node=node, **T)
    ok(admin, "/operations/replica", action="sync", node=node, **T)
    ok(admin, "/operations/replica", action="restart", node=node, **T)
    ok(admin, "/operations/optimize", final="1", **T)
    ok(admin, "/operations/optimize", partition="202601", **T)
    ok(admin, "/operations/kill", node=node, query_id="console-nothing")
    ok(admin, "/operations/replica", action="light", node=node, **T)
    for work in WORK:
        ok(admin, "/operations/merges", action="stop", work=work, node=node, **T)
        ok(admin, "/operations/merges", action="start", work=work, node=node, **T)
    if os.environ.get("CONSOLE_TEST_CACHES"):       # makes queries of others slower for a moment
        for command in COMMANDS:
            ok(admin, "/operations/system", command=command, node=node)
    else:
        ok(admin, "/operations/system", command="flush_logs", node=node)


def test_mutation(admin):
    node = NODES[0]
    run(admin, "CREATE TABLE %s.broken (x String) ENGINE = ReplicatedMergeTree ORDER BY tuple()" % DB)
    run(admin, "INSERT INTO %s.broken VALUES ('a')" % DB)
    run(admin, "ALTER TABLE %s.broken UPDATE x = toString(toUInt8(x)) WHERE 1" % DB)
    for _ in range(20):
        time.sleep(1)
        admin.http.app.state.ch.cache.clear()
        page = admin.get("/merges").text
        if "failing, " in page:
            break
    assert "CANNOT_PARSE_TEXT" in page
    assert "mutations fail" in text(admin.get("/"))
    number = re.search(r'name="table" value="broken"><input type="hidden" name="mutation" value="([^"]+)"', page)[1]
    ok(admin, "/operations/kill-mutation", database=DB, table="broken", mutation=number, node=node)
    assert "failing, " not in admin.get("/merges").text
    ok(admin, "/tables/drop", "broken", database=DB, table="broken")


def test_views_and_dictionaries(admin):
    run(admin, "CREATE DICTIONARY %s.names (id UInt64, note String) PRIMARY KEY id SOURCE(NULL()) LAYOUT(FLAT()) LIFETIME(0)" % DB)
    ok(admin, "/operations/system", command="reload_dictionary", database=DB, name="names", node=NODES[0])
    assert "loaded" in text(admin.get("/objects"))
    run(admin, "CREATE MATERIALIZED VIEW %s.mv ENGINE = ReplicatedMergeTree ORDER BY id AS SELECT id FROM %s.events" % (DB, DB))
    assert "mv" in text(admin.get("/objects"))


def test_tables(admin):
    ok(admin, "/tables/ttl", "events", column="day", days="10000", **T)
    assert "toIntervalDay(10000)" in admin.get("/table", **T).text
    ok(admin, "/tables/materialize", "events", what="ttl", **T)
    assert value(admin, "SELECT count() FROM %s.events" % DB) == "900"
    ok(admin, "/tables/ttl", "events", action="remove", **T)
    ok(admin, "/tables/partition", "events", partition="202602", **T)
    assert value(admin, "SELECT countIf(toYYYYMM(day) = 202602) FROM %s.events" % DB) == "0"
    ok(admin, "/tables/partition", "events", partition="202603", action="detach", **T)
    march = "SELECT countIf(toYYYYMM(day) = 202603) FROM %s.events" % DB
    assert value(admin, march) == "0" and "detached by a person" in text(admin.get("/table", view="parts", **T))
    ok(admin, "/tables/partition", partition="202603", action="attach", node=NODES[0], **T)
    assert value(admin, march, NODES[0]) == "310"
    run(admin, "ALTER TABLE %s.events ADD INDEX i note TYPE bloom_filter GRANULARITY 1" % DB)
    ok(admin, "/tables/materialize", what="index:i", **T)
    ok(admin, "/tables/comment", column="", comment="it's a test", **T)
    ok(admin, "/tables/comment", column="id", comment="the key", **T)
    assert "the key" in admin.get("/table", **T).text and "it&#39;s a test" in admin.get("/table", **T).text
    run(admin, "CREATE TABLE %s.scratch AS %s.events" % (DB, DB))
    run(admin, "INSERT INTO %s.scratch SELECT * FROM %s.events" % (DB, DB))
    ok(admin, "/tables/truncate", "scratch", database=DB, table="scratch")
    assert value(admin, "SELECT count() FROM %s.scratch" % DB) == "0"
    ok(admin, "/tables/drop", "scratch", database=DB, table="scratch")
    assert admin.get("/table", database=DB, table="scratch").status_code == 400


def test_table_outside_a_replicated_database(admin):
    plain = {"database": DB + "_plain", "table": "t"}
    run(admin, "CREATE DATABASE %s ON CLUSTER ch_cluster" % plain["database"])
    run(admin, "CREATE TABLE %s.t ON CLUSTER ch_cluster (d Date, x UInt8) ENGINE = ReplicatedMergeTree PARTITION BY d ORDER BY x" % plain["database"])
    ok(admin, "/tables/ttl", "t", column="d", days="100", **plain)
    ok(admin, "/tables/truncate", "t", **plain)
    ok(admin, "/tables/drop", "t", **plain)
    for n in NODES:
        answer = admin.post("/sql/csv", sql="SELECT count() FROM system.tables WHERE database = '%s'" % plain["database"], node=n)
        assert answer.status_code == 400 or answer.text.split()[1] == "0"


@pytest.mark.skipif(not os.environ.get("CONSOLE_TEST_BACKUP"), reason="CONSOLE_TEST_BACKUP is not set")
def test_backup_and_restore(admin):
    shown, _ = admin.change("/backups/start", database=DB)
    name = re.search(r"manual-[0-9TZ]+", shown.text)[0]

    def wait(done):
        for _ in range(40):
            answer = admin.get("/backups")
            page = text(answer)
            assert "failed " + name not in page, page
            if done(answer.text, page):
                return
            time.sleep(2)
        raise AssertionError(page)
    wait(lambda html, page: '<option value="%s">' % name in html)
    assert name in admin.get("/backups").text
    ok(admin, "/backups/restore", backup=name, source=DB, new=RESTORED)
    wait(lambda html, page: page.count("restored " + name) == 2)     # in memory and in the log
    assert value(admin, "SELECT count() FROM %s.events" % RESTORED) == value(admin, "SELECT count() FROM %s.events" % DB)
    assert "exists already" in admin.post("/backups/restore", backup=name, source=DB, new=RESTORED).text
