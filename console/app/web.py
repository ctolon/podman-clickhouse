"""Shared parts of all pages: the request context, access checks, panels and formatting."""
import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from .clickhouse import ClickHouseError, new_id
from .security import Action, audit, same
from .sqlgen import Invalid

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.autoescape = True     # for every template, whatever its file name is
MENU = (
    ("Watch", (("/", "Overview", None), ("/metrics", "Metrics", None), ("/queries", "Queries", None), ("/errors", "Errors", None))),
    ("Data", (("/storage", "Storage", None), ("/merges", "Merges", None), ("/replication", "Replication", None), ("/keeper", "Keeper", None), ("/objects", "Views, dictionaries", None), ("/backups", "Backups", None))),
    ("Manage", (("/sql", "SQL", ("sql_read", "sql_write")), ("/operations", "Operations", ("operations",)), ("/users", "Users", None), ("/server", "Server", None), ("/recovery", "Replica recovery", ("recovery",)), ("/flags", "Features", None))),
)


def size(value):
    value = float(value or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024:
            break
        value /= 1024
    else:
        unit = "PiB"
    return "%.0f %s" % (value, unit) if unit == "B" or value >= 100 else "%.1f %s" % (value, unit)


def count(value):
    return "{:,}".format(int(value or 0))


def duration(seconds):
    seconds = float(seconds or 0)
    if seconds < 60:
        return "%.2f s" % seconds if 0 < seconds < 10 else "%.0f s" % seconds
    m = int(seconds) // 60
    big, small = ("%d d", m // 1440), ("%d h", m // 60 % 24)
    if m < 1440:
        big, small = (("%d h", m // 60), ("%d min", m % 60)) if m >= 60 else (("%d min", m), ("", 0))
    return big[0] % big[1] + (" " + small[0] % small[1] if small[1] else "")


KINDS = {"size": size, "count": count, "duration": duration, "ms": lambda v: duration((v or 0) / 1000), "percent": lambda v: "%.0f %%" % (v or 0)}
NUMBERS = (*KINDS, "number")


def link(path, **query):
    query = {k: v for k, v in query.items() if v not in (None, "")}
    return path + ("?" + urlencode(query) if query else "")


@dataclass
class Cell:
    text: str
    kind: str = ""
    href: str = ""
    state: str = ""     # ok, warn or bad; the text always says it too
    raw: object = ""    # for sorting in the browser


@dataclass
class Panel:
    """A table on a page. A failed query becomes a message inside the panel, never a broken page."""
    title: str
    columns: list = field(default_factory=list)
    rows: list = field(default_factory=list)        # [(cells, forms)]
    data: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    empty: str = "Nothing to show"
    note: str = ""

    @property
    def id(self):
        return "p-" + "".join(ch if ch.isalnum() else "-" for ch in self.title.lower())

    def fill(self, columns, dicts, kinds=None, links=None, forms=()):
        """Columns that start with _ are not shown. A column of kind 'state' holds 'ok:text', 'warn:text', 'bad:text' or plain text."""
        kinds, links = kinds or {}, links or {}
        self.columns, self.data = [(c, kinds.get(c, "")) for c in columns if not c.startswith("_")], dicts
        for row in dicts:
            cells = []
            for c, kind in self.columns:
                value, state = row[c], ""
                raw = value if isinstance(value, (int, float)) else ""
                if kind == "state" and str(value).startswith(("ok:", "warn:", "bad:")):
                    state, _, value = value.partition(":")
                    raw = {"bad": 0, "warn": 1, "ok": 2}[state]
                elif kind in KINDS:
                    value = "" if value is None else KINDS[kind](value)
                elif isinstance(value, list):
                    value = ", ".join(map(str, value))
                cells.append(Cell("" if value is None else str(value), kind, (links[c](row) or "") if c in links and value not in (None, "") else "", state, raw))
            self.rows.append((cells, [f for f in (make(row) for make in forms) if f]))
        return self


def button(label, url, /, **fields):
    return {"label": label, "url": url, "fields": fields}


class Context:
    """One request of a person who is logged in."""

    def __init__(self, request, session, form=None):
        self.request, self.session, self.form = request, session, form
        self.settings, self.ch = request.app.state.settings, request.app.state.ch
        self.address = request.client.host if request.client else ""
        self.asof = None        # the oldest answer on the page

    def on(self, key):
        return self.settings.on(key)

    def need(self, *keys):
        if not any(self.on(k) for k in keys):
            raise HTTPException(404)

    def field(self, name, default=""):
        value = (self.form if self.form is not None else self.request.query_params).get(name, default)
        return value.strip() if isinstance(value, str) else default

    def secret(self, name):
        """A field exactly as typed: passwords and SQL."""
        value = self.form.get(name)
        return value if isinstance(value, str) else ""

    def fields(self, name):
        return [v for v in self.form.getlist(name) if isinstance(v, str) and v]

    def node(self, value=None, everywhere=False):
        """A node name from the browser is only accepted when it is in the configuration."""
        value = self.field("node") if value is None else value
        if everywhere and value == "all":
            return list(self.settings.nodes)
        if value not in self.settings.nodes:
            raise Invalid("Choose a node")
        return [value] if everywhere else value

    def render(self, name, status=200, **values):
        menu = [(group, [(url, title) for url, title, keys in items if not keys or any(self.on(k) for k in keys)]) for group, items in MENU]
        asof = time.strftime("%H:%M:%S UTC", time.gmtime(self.asof)) if self.asof else ""
        return page(self.request, name, status, session=self.session, on=self.on, menu=menu, nodes=self.settings.nodes, asof=asof, **values)

    async def ask(self, sql, node=None, ttl=15, shared=False, **params):
        """Every query of a page goes through the cache and the limits of clickhouse.py."""
        r = await self.ch.panel(self.session.login, sql, node, params, ttl, shared, self.request.url.path.strip("/").partition("/")[0] or "overview")
        if ttl <= 60:       # slower parts have their own rhythm
            self.asof = min(self.asof or r.at, r.at)
        return r

    async def rows(self, sql, node=None, ttl=15, shared=False, **params):
        return (await self.ask(sql, node, ttl, shared, **params)).dicts()

    async def fresh(self, sql, node=None, **params):
        """For decisions about a change: never from the cache."""
        async with self.ch.slot("panel"):
            return (await self.ch.query(self.session.login, sql, node, params=params, settings=self.ch.panel_settings(), query_id=new_id("panel-"), comment="console:check", seconds=self.settings.panel_max_seconds)).dicts()

    async def panel(self, title, sql, kinds=None, links=None, forms=(), empty="Nothing to show", note="", node=None, ttl=15, **params):
        p = Panel(title, empty=empty, note=note)
        try:
            r = await self.ask(sql, node, ttl, **params)
            return p.fill(r.columns, r.dicts(), kinds, links, forms)
        except ClickHouseError as e:
            p.errors.append(explain(e))
            return p

    async def every(self, sql, ttl=15, shared=False, **params):
        """The same query on every node: {node: Result or ClickHouseError}. Works without the REMOTE privilege and shows which node is missing."""
        nodes = self.settings.nodes
        answers = await asyncio.gather(*(self.ask(sql, n, ttl, shared, **params) for n in nodes), return_exceptions=True)
        for a in answers:
            if isinstance(a, BaseException) and not isinstance(a, ClickHouseError):
                raise a
        return dict(zip(nodes, answers))

    async def each(self, title, sql, kinds=None, links=None, forms=(), empty="Nothing to show", note="", order=None, ttl=15, shared=False, **params):
        p, columns, dicts = Panel(title, empty=empty, note=note), ["Node"], []
        for n, a in (await self.every(sql, ttl, shared, **params)).items():
            if isinstance(a, ClickHouseError):
                if a.name != "UNKNOWN_TABLE":       # a log table appears on a node with its first entry
                    p.errors.append((n, explain(a)))
            else:
                columns = ["Node", *a.columns]
                dicts += [{"Node": n, **row} for row in a.dicts()]
        grouped = {}
        for n, text in p.errors:
            grouped.setdefault(text, []).append(n)
        p.errors = [text if len(on) == len(self.settings.nodes) else "%s: %s" % (", ".join(on), text) for text, on in grouped.items()]
        if order:
            dicts.sort(key=lambda row: row[order], reverse=True)
        return p.fill(columns, dicts, kinds, links, forms)

    def propose(self, **action):
        """The only way to a change: it waits in the session until the person confirms it."""
        self.need(action["feature"])
        return RedirectResponse("/confirm/" + self.session.propose(Action(**action)), 303)

    def audit(self, event, **details):
        audit(event, self.session, self.address, **details)


def explain(error):
    text = str(error)
    if error.name == "ACCESS_DENIED":
        return "You do not have the rights for this part. " + text
    if error.name == "NO_NODE":
        return "Not reachable"
    if error.name in ("TIMEOUT_EXCEEDED", "MEMORY_LIMIT_EXCEEDED", "TOO_MANY_ROWS_OR_BYTES"):
        return "Stopped by the limits of the console, to protect the cluster. Choose a shorter period. " + text
    return text


def page(request, name, status=200, **values):
    values = {"title_app": request.app.state.settings.title, "session": None, "menu": [], "asof": "", "crumbs": [], "refresh": 0, "NUMBERS": NUMBERS, "path": request.url.path,
              "on": lambda key: False, "link": link, **values}
    return templates.TemplateResponse(request=request, name=name, context=values, status_code=status)


def cookie_name(settings):
    return "__Host-console" if settings.cookie_secure else "console"


class NotLoggedIn(Exception):
    pass


def current(request):
    state = request.app.state
    return state.sessions.get(request.cookies.get(cookie_name(state.settings)), touch="refresh" not in request.query_params)


def check_origin(request):
    """Browsers send Origin with every POST. It must be this very host."""
    origin = urlsplit(request.headers.get("origin", ""))
    if origin.scheme not in ("http", "https") or not same(origin.netloc.lower(), request.headers.get("host", "").lower()):
        raise HTTPException(403, "The request did not come from this site. If a reverse proxy is in front, it must pass the Host header on unchanged")


async def reader(request: Request):
    """Dependency of every GET page."""
    session = current(request)
    if not session:
        raise NotLoggedIn
    return Context(request, session)


async def writer(request: Request):
    """Dependency of every POST: login, origin and CSRF token."""
    check_origin(request)
    session = current(request)
    if not session:
        raise NotLoggedIn
    form = await request.form(max_files=0, max_fields=200)
    token = form.get("csrf")
    if not isinstance(token, str) or not same(token, session.csrf):
        raise HTTPException(403, "The form is not valid any more. Open the page again")
    return Context(request, session, form)
