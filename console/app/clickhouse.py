"""Access to ClickHouse over HTTP. This file also keeps the load budget: cache, single-flight, concurrency and limits per query."""
import asyncio
import json
import re
import secrets
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import httpx


class ClickHouseError(Exception):
    def __init__(self, text):
        names = re.findall(r"\(([A-Z][A-Z0-9_]+)\)", text)
        self.name = names[-1] if names else "ERROR"
        text = re.sub(r"^Code: \d+\. DB::Exception: ", "", text.strip())
        super().__init__(re.sub(r"\s*\(version [^)]*\)\)?\s*$", "", text)[:2000])


class NodeDown(Exception):
    pass


@dataclass
class Login:
    """A ClickHouse account. readonly = 1 forbids every setting; plain means a profile refuses the limits of the console."""
    user: str
    password: str = field(repr=False)
    readonly: int = 0
    plain: bool = False
    node: str = ""
    caps: dict = field(default_factory=dict)        # limits of the account; the console never raises them


@dataclass
class Result:
    columns: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    node: str = ""
    text: str = ""
    seconds: float = 0
    read_rows: int = 0
    read_bytes: int = 0
    memory: int = 0
    truncated: bool = False
    query_id: str = ""
    size: int = 0
    at: float = 0

    def dicts(self):
        return [dict(zip(self.columns, row)) for row in self.rows]


def new_id(kind=""):
    return "console-" + kind + secrets.token_hex(12)


def allowed(login, settings):
    if login.readonly == 1:
        return {}
    if login.plain:
        settings = {k: v for k, v in settings.items() if k == "readonly"}
    return {k: str(min(v, login.caps[k]) if login.caps.get(k) else v) for k, v in settings.items()}


class Cache:
    """Answers for a few seconds. Equal questions at the same time wait for one query. The key contains the ClickHouse user."""

    def __init__(self, limit):
        self.limit, self.size, self.items, self.flights = limit, 0, OrderedDict(), {}
        self.hits = self.misses = self.round = 0

    def drop(self, key):
        item = self.items.pop(key, None)
        self.size -= item[1].size if item else 0

    def clear(self, user=None):
        """After a change the person must see it. A query that is still running may hold the old state, so it is not stored."""
        self.round += 1
        for key in [k for k in self.items if user is None or k[0] == user]:
            self.drop(key)

    async def get(self, key, ttl, make):
        now = time.monotonic()
        item = self.items.get(key)
        if item and item[0] > now:
            self.hits += 1
            self.items.move_to_end(key)
            return self.answer(item[1])
        if key in self.flights and self.flights[key][0] == self.round:
            self.hits += 1
            return self.answer(await asyncio.shield(self.flights[key][1]))
        self.misses += 1
        flight = (self.round, asyncio.ensure_future(self.fill(key, ttl, make, self.round)))
        self.flights[key] = flight
        flight[1].add_done_callback(lambda _: self.flights.pop(key) if self.flights.get(key) is flight else None)
        return self.answer(await asyncio.shield(flight[1]))       # a viewer who leaves does not stop it for the others

    @staticmethod
    def answer(value):
        if isinstance(value, ClickHouseError):
            raise value
        return value

    async def fill(self, key, ttl, make, started):
        try:
            value = await make()
        except ClickHouseError as e:        # also for a moment: an error must not cause a storm of queries
            value, ttl = e, min(ttl, 5)
            value.size, value.at = 500, time.time()
        except Exception as e:
            return ClickHouseError("The console could not ask ClickHouse: %s (CONSOLE)" % e.__class__.__name__)
        if started == self.round and value.size <= self.limit // 4:
            self.drop(key)
            self.items[key] = (time.monotonic() + ttl, value)
            self.size += value.size
            while self.size > self.limit or len(self.items) > 2000:
                self.drop(next(iter(self.items)))
        return value


class ClickHouse:
    def __init__(self, settings, transport=None):
        self.s = settings
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(settings.sql_max_seconds + 15, connect=3, pool=10), transport=transport, trust_env=False,
                                      limits=httpx.Limits(max_connections=settings.concurrent_queries + 12, max_keepalive_connections=settings.concurrent_queries, keepalive_expiry=5))
        self.cache = Cache(settings.cache_mb << 20)
        self.slots = {"panel": asyncio.Semaphore(settings.concurrent_queries), "sql": asyncio.Semaphore(4), "change": asyncio.Semaphore(4)}
        self.stuck = {}     # node -> (since, shortest queue), see health.py
        self.down = {}      # node -> time until which panels do not try again
        self.monitor = Login(settings.monitor_user, settings.monitor_password, readonly=1) if settings.monitor_user else None
        self.monitor_ready, self.monitor_lock = None, asyncio.Lock()

    async def close(self):
        await self.http.aclose()

    @asynccontextmanager
    async def slot(self, kind):
        """The number of queries is limited for the whole console, however many people use it."""
        try:
            await asyncio.wait_for(self.slots[kind].acquire(), 20)
        except TimeoutError:
            raise ClickHouseError("The console is busy: all query slots are in use. Try again in a moment (CONSOLE_BUSY)") from None
        try:
            yield
        finally:
            self.slots[kind].release()

    def panel_settings(self):
        return {"max_execution_time": self.s.panel_max_seconds, "max_threads": self.s.panel_max_threads, "max_memory_usage": self.s.panel_max_memory_mb << 20, "priority": 10,
                "max_result_rows": 10000, "max_result_bytes": 10 << 20, "result_overflow_mode": "throw", "skip_unavailable_shards": 1, "cancel_http_readonly_queries_on_client_close": 1}

    async def raw(self, login, sql, node, params=None, settings=None, fmt="JSONCompact", query_id="", seconds=0, comment="console", max_mb=0):
        """One attempt on one node. Returns a Result with the text of the answer."""
        query = {"default_format": fmt, "wait_end_of_query": "1", "query_id": query_id or new_id()}
        query.update({"param_" + k: str(v) for k, v in (params or {}).items()})
        if login.readonly != 1:
            query["log_comment"] = comment
            query.update(allowed(login, settings or {}))
        limit = (max_mb or self.s.max_response_mb) << 20
        timeout = httpx.Timeout(seconds + 15, connect=3, pool=10) if seconds else httpx.USE_CLIENT_DEFAULT
        body = bytearray()
        try:
            async with self.http.stream("POST", "http://%s:%d/" % (node, self.s.port), params=query, content=sql.encode(),
                                        auth=httpx.BasicAuth(login.user, login.password), timeout=timeout) as answer:
                async for chunk in answer.aiter_bytes():
                    body += chunk
                    if len(body) > limit:
                        raise ClickHouseError("The result is larger than %d MB. Add a LIMIT or select fewer columns. (RESULT_TOO_LARGE)" % (limit >> 20))
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            self.down[node] = time.monotonic() + 5
            raise NodeDown("%s is not reachable" % node) from e
        except httpx.HTTPError as e:
            raise ClickHouseError("%s did not answer (%s). A change may still have been executed: check before repeating it. (NO_ANSWER)" % (node, e.__class__.__name__)) from e
        self.down.pop(node, None)
        text = body.decode(errors="replace")
        if answer.status_code != 200 or "x-clickhouse-exception-code" in answer.headers:
            raise ClickHouseError(text or "HTTP %d" % answer.status_code)
        try:
            summary = {k: int(v) for k, v in json.loads(answer.headers.get("x-clickhouse-summary", "{}")).items()}
        except ValueError:
            summary = {}
        return Result(node=node, text=text, query_id=query["query_id"], size=len(body), at=time.time(), seconds=summary.get("elapsed_ns", 0) / 1e9,
                      read_rows=summary.get("read_rows", 0), read_bytes=summary.get("read_bytes", 0), memory=summary.get("memory_usage", 0))

    async def first(self, login, sql, node=None, **options):
        """Without a node: the first one that accepts the connection. A statement is never sent twice."""
        order = [node] if node else sorted(self.s.nodes, key=lambda n: (self.down.get(n, 0) > time.monotonic(), n != login.node))
        for n in order:
            try:
                answer = await self.raw(login, sql, n, **options)
            except NodeDown:
                continue
            if not node:
                login.node = n
            return answer
        raise ClickHouseError("No ClickHouse node is reachable: %s (NO_NODE)" % ", ".join(order))

    async def stream(self, login, sql, node, settings, fmt, query_id, comment):
        """Opens an answer that is passed on piece by piece. ClickHouse has finished the query when this returns, so an error is known in time."""
        params = {"default_format": fmt, "wait_end_of_query": "1", "query_id": query_id}
        if login.readonly != 1:
            params.update({"log_comment": comment, **allowed(login, settings)})
        for n in [node] if node else self.s.nodes:
            request = self.http.build_request("POST", "http://%s:%d/" % (n, self.s.port), params=params, content=sql.encode())
            try:
                answer = await self.http.send(request, auth=httpx.BasicAuth(login.user, login.password), stream=True)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                continue
            except httpx.HTTPError as e:
                raise ClickHouseError("%s did not answer (%s) (NO_ANSWER)" % (n, e.__class__.__name__)) from e
            if answer.status_code != 200 or "x-clickhouse-exception-code" in answer.headers:
                try:
                    text = (await answer.aread()).decode(errors="replace")
                finally:
                    await answer.aclose()
                raise ClickHouseError(text)
            return answer
        raise ClickHouseError("No ClickHouse node is reachable (NO_NODE)")

    async def query(self, login, sql, node=None, **options):
        r = await self.first(login, sql, node, **options)
        try:
            data = json.loads(r.text)
            r.columns, r.rows, r.text = [c["name"] for c in data["meta"]], data["data"], ""
            r.size *= 6         # parsed rows need several times the memory of the text
        except (ValueError, KeyError, TypeError, AttributeError):
            r.columns, r.rows, r.text = [], [], r.text[:200000]     # no result, or a FORMAT clause in the statement
        return r

    async def panel(self, login, sql, node=None, params=None, ttl=15, shared=False, comment=""):
        """A query of a page: cached per user, limited, and with low priority. shared: node numbers only, may use the monitor account."""
        if shared and self.monitor and await self.use_monitor():
            login = self.monitor
        options = {"params": params, "settings": self.panel_settings(), "comment": "console:panel" + (":" + comment if comment else ""), "seconds": self.s.panel_max_seconds}

        async def make():
            async with self.slot("panel"):
                if node and self.down.get(node, 0) > time.monotonic():
                    raise ClickHouseError("%s is not reachable (NO_NODE)" % node)
                return await self.query(login, sql, node, query_id=new_id("panel-"), **options)
        key = (login.user, node, sql, tuple(sorted((params or {}).items())))
        return await self.cache.get(key, ttl, make)

    async def adapt(self, login):
        """Learns which settings an account accepts. Returns the row of the login check."""
        login.readonly = 1
        row = (await self.query(login, "SELECT currentUser() AS user, version() AS version, toUInt8(getSetting('readonly')) AS readonly, "
                               "toString(getSetting('max_memory_usage')) AS max_memory_usage, toString(getSetting('max_threads')) AS max_threads, toString(getSetting('max_execution_time')) AS max_execution_time", query_id=new_id("panel-"), seconds=10)).dicts()[0]
        login.readonly = row["readonly"]
        for k in ("max_memory_usage", "max_threads", "max_execution_time"):
            found = re.search(r"\d+", row.get(k) or "")
            login.caps[k] = int(found[0]) if found else 0
        if login.readonly != 1:
            try:
                await self.query(login, "SELECT 1", settings=self.panel_settings(), query_id=new_id("panel-"), seconds=10, comment="console:login")
            except ClickHouseError as e:
                if e.name in ("NO_NODE", "NO_ANSWER"):
                    raise
                login.plain = True
        return row

    async def use_monitor(self):
        async with self.monitor_lock:
            return await self.check_monitor()

    async def check_monitor(self):
        if self.monitor_ready is None or self.monitor_ready[0] < time.monotonic():
            try:
                await self.adapt(self.monitor)
                self.monitor_ready = (time.monotonic() + 3600, True)
            except ClickHouseError as e:
                if e.name not in ("NO_NODE", "NO_ANSWER"):
                    print("The monitor account cannot be used: %s. Shared panels use the account of the viewer" % e.name, flush=True)
                self.monitor_ready = (time.monotonic() + 60, False)
        return self.monitor_ready[1]
