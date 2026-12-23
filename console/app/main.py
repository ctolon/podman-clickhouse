"""The application: login, middleware and error pages. Start with: python -m app.main"""
import argparse
import os
import secrets
import ssl
import sys
import urllib.request
from contextlib import asynccontextmanager

import uvicorn
from fastapi import Depends, FastAPI, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import change, read
from .clickhouse import ClickHouse, ClickHouseError, Login
from .config import CONFIG, SECRETS, ConfigError, load
from .security import Session, Sessions, Throttle, audit, same
from .sqlgen import Invalid
from .web import HERE, Context, NotLoggedIn, check_origin, cookie_name, current, explain, page, writer

HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self'; img-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",       # no-referrer would make browsers send Origin: null
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store",
}
NO_TELEMETRY = {"tracing": False, "metrics": False, "logs": False, "operation_spans": False, "auto_configure": False}


class Guard:
    """Security headers on every answer."""

    def __init__(self, app):
        self.app, self.headers = app, [(k.lower().encode(), v.encode()) for k, v in HEADERS.items()]

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                names = {k for k, _ in self.headers}
                message["headers"] = [h for h in message.get("headers", []) if h[0].lower() not in names] + self.headers
            await send(message)
        await self.app(scope, receive, send_with_headers)


def create_app(settings, ch=None):
    @asynccontextmanager
    async def lifespan(app):
        yield
        await app.state.ch.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan, max_body_size=1 << 20, telemetry=NO_TELEMETRY)
    app.state.settings, app.state.ch = settings, ch or ClickHouse(settings)
    app.state.sessions = Sessions(settings.session_idle * 60, settings.session_max * 3600, settings.max_sessions)
    app.state.per_user, app.state.per_address = Throttle(5), Throttle(30)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts), www_redirect=False)
    app.add_middleware(Guard)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.include_router(read.router)
    app.include_router(change.router)
    options = {"httponly": True, "samesite": "strict", "secure": settings.cookie_secure, "path": "/"}
    login_cookie = cookie_name(settings) + "-login"

    @app.get("/healthz")
    async def healthz():
        return PlainTextResponse("ok")

    def login_page(request, status=200, error="", user=""):
        token = secrets.token_urlsafe(32)
        answer = page(request, "login.html", status, title="Log in", error=error, user=user, token=token)
        answer.set_cookie(login_cookie, token, max_age=3600, **options)
        return answer

    @app.get("/login")
    async def login_form(request: Request):
        return RedirectResponse("/", 303) if current(request) else login_page(request)

    @app.post("/login")
    async def login(request: Request):
        check_origin(request)
        form = await request.form(max_files=0, max_fields=10)
        user, password, token = (v if isinstance(v, str) else "" for v in (form.get("user"), form.get("password"), form.get("token")))
        user, address = user.strip()[:200], request.client.host if request.client else ""
        if not token or not same(token, request.cookies.get(login_cookie)):
            return login_page(request, 403, "Your browser did not send the cookie back. Try again. If this repeats, the console is opened over plain HTTP while web.cookie_secure is true", user)
        if not user or not password:
            return login_page(request, 400, "Enter a user name and a password", user)
        if app.state.per_user.blocked((user, address)) or app.state.per_address.blocked(address):
            audit("login_blocked", address=address, user=user)
            return login_page(request, 429, "Too many failed attempts. Wait 5 minutes", user)
        app.state.per_user.fail((user, address))
        app.state.per_address.fail(address)
        account = Login(user, password)
        try:
            async with app.state.ch.slot("panel"):
                r = await app.state.ch.adapt(account)
        except ClickHouseError as e:
            audit("login_failed", address=address, user=user, reason=e.name)
            if e.name in ("AUTHENTICATION_FAILED", "REQUIRED_PASSWORD"):
                return login_page(request, 401, "Wrong user name or password, or this user may not log in from the address of the console", user)
            app.state.per_user.forgive((user, address))
            app.state.per_address.forgive(address)
            return login_page(request, 503, "ClickHouse is not reachable from the console" if e.name == "NO_NODE" else "ClickHouse refused the login: " + e.name, user)
        app.state.per_user.failed.pop((user, address), None)
        app.state.per_address.forgive(address)
        account.user = r["user"]
        session = Session(account, r["version"])
        app.state.sessions.drop(request.cookies.get(cookie_name(settings)))
        answer = RedirectResponse("/", 303)
        answer.set_cookie(cookie_name(settings), app.state.sessions.add(session), max_age=settings.session_max * 3600, **options)
        answer.delete_cookie(login_cookie, **options)
        audit("login", session, address)
        return answer

    @app.post("/logout")
    async def logout(c: Context = Depends(writer)):
        app.state.sessions.drop(c.request.cookies.get(cookie_name(settings)))
        c.audit("logout")
        answer = RedirectResponse("/login", 303)
        answer.delete_cookie(cookie_name(settings), **options)
        return answer

    def problem(request, status, message):
        session, values = current(request), {"title": "Not possible" if status == 400 else "Error", "message": message, "back": ""}
        return Context(request, session).render("message.html", status, **values) if session else page(request, "message.html", status, **values)

    @app.exception_handler(NotLoggedIn)
    async def not_logged_in(request, e):
        if request.url.path.startswith("/suggest") or "json" in request.query_params or "refresh" in request.query_params:
            return PlainTextResponse("not logged in", 401)
        return RedirectResponse("/login", 303)

    @app.exception_handler(Invalid)
    async def invalid(request, e):
        return problem(request, 400, str(e))

    @app.exception_handler(ClickHouseError)
    async def refused(request, e):
        return problem(request, 502 if e.name in ("NO_NODE", "NO_ANSWER") else 400, explain(e))

    @app.exception_handler(HTTPException)
    async def http_error(request, e):
        plain = {"Not Found": "This page does not exist or is not enabled", "Method Not Allowed": "This address cannot be opened like this"}
        return problem(request, e.status_code, plain.get(e.detail, e.detail))

    @app.exception_handler(Exception)
    async def crash(request, e):
        return PlainTextResponse("Internal error. See the log of the console", 500, headers=HEADERS)

    return app


def main():
    args = argparse.ArgumentParser(prog="python -m app.main", description="ClickHouse web console")
    args.add_argument("command", nargs="?", choices=["run", "check", "health"], default="run", help="check only reads the files, health asks a running console")
    args.add_argument("--config", default=os.environ.get("CONFIG_FILE") or CONFIG)
    args.add_argument("--secrets", default=os.environ.get("SECRET_FILE"), help="default: %s if it exists" % SECRETS)
    args = args.parse_args()
    try:
        settings = load(args.config, args.secrets or SECRETS, secret_needed=bool(args.secrets))
    except ConfigError as e:
        sys.exit("Configuration error: %s" % e)
    tls = bool(settings.tls_cert)
    if args.command == "check":
        return print("The configuration is valid. Features: " + (", ".join(sorted(settings.flags)) or "none"))
    if args.command == "health":
        context = ssl.create_default_context()
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE      # it only asks itself
        host = settings.allowed_hosts[0].replace("*", "health")
        address = "127.0.0.1" if settings.listen_host == "0.0.0.0" else settings.listen_host
        request = urllib.request.Request("%s://%s:%d/healthz" % ("https" if tls else "http", address, settings.listen_port), headers={"Host": host})
        sys.exit(urllib.request.urlopen(request, timeout=4, context=context if tls else None).status != 200)
    audit("start", nodes=settings.nodes, flags=sorted(settings.flags), read_only=settings.read_only)
    # One process only: sessions, cache and pending changes live in its memory
    uvicorn.run(create_app(settings), host=settings.listen_host, port=settings.listen_port, workers=1, access_log=False, server_header=False, ssl_certfile=settings.tls_cert or None, ssl_keyfile=settings.tls_key or None,
                ssl_keyfile_password=settings.tls_key_password or None, forwarded_allow_ips=",".join(settings.trusted_proxies), timeout_graceful_shutdown=10)


if __name__ == "__main__":
    main()
