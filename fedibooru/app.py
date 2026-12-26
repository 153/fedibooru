"""The web application."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from . import __version__, boorus, subdomains
from .accounts import bot, instance_keys
from .ap import wants_activitypub
from .ap.routes import router as ap_router
from .ap.worker import worker
from .config import settings
from .db import SessionLocal, init_db
from .errors import ServiceError
from .web.account_routes import router as account_router
from .web.message_routes import router as message_router
from .web.artist_routes import router as artist_router
from .web.api_routes import router as api_router
from .web.deps import HERE, LoginRequired, current_user, render
from .web.routes import router as web_router


log = logging.getLogger("fedibooru")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    with SessionLocal() as db:
        instance_keys(db)
        bot(db)
        boorus.load_admin_settings(db)
    if settings.secret_is_random:
        log.warning("No secret is set in config.toml, so everyone will be logged out when the server restarts.")
    if settings.delivery:
        worker.start()
    log.info("fedibooru %s is serving %s", __version__, settings.base_url)
    yield
    if settings.delivery:
        worker.stop()


def _set_up_logging() -> None:
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        log.propagate = False


def _user(request: Request):
    with SessionLocal() as db:
        return current_user(request, db)


def _for_software(request: Request) -> bool:
    """Whether to answer with JSON rather than a page."""
    return (wants_activitypub(request.headers.get("accept")) or request.url.path.endswith("/inbox")
            or request.url.path.endswith(".json") or request.url.path.startswith(("/.well-known", "/nodeinfo", "/ap/", "/api/", "/file/", "/thumb/", "/logo/", "/proposal/")))


def create_app() -> FastAPI:
    _set_up_logging()
    app = FastAPI(title="fedibooru", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SessionMiddleware, secret_key=settings.secret, session_cookie=subdomains.cookie_name("fedibooru_session"), domain=subdomains.cookie_domain(),
                       same_site="lax", https_only=settings.secure_cookies, max_age=90 * 86400)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.method == "POST" and not request.url.path.endswith("/inbox"):       # inboxes count for themselves
            length = request.headers.get("content-length", "")
            if not length.isdigit():
                return Response("The size of the form is missing.", status_code=411)
            if int(length) > settings.upload_max_bytes + 3_000_000:
                return Response(f"That's too big. The most is {settings.upload_max_mb} MB.", status_code=413)
        response = await call_next(request)
        for name, value in {
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'none'; img-src * data: blob:; media-src * blob:; style-src 'self'; script-src 'self'; "
                                       f"connect-src 'self'; form-action {subdomains.form_action()}; base-uri 'none'; frame-ancestors 'none'",
        }.items():
            response.headers.setdefault(name, value)
        return response

    routers = (ap_router, api_router, account_router, message_router, artist_router, web_router)
    app.add_middleware(subdomains.Subdomains, segments=subdomains.segments_of(r for router in routers for r in router.routes))

    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    for router in routers:
        app.include_router(router)

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, exc: LoginRequired):
        back = request.url.path if request.method == "GET" else "/"
        if back != "/" and request.url.query:
            back += f"?{request.url.query}"
        return RedirectResponse(f"/login?next={quote(back, safe='')}", status_code=303)

    @app.exception_handler(ServiceError)
    async def service_error(request: Request, exc: ServiceError):
        if request.url.path.endswith(".json"):              # the Danbooru-style API: say it as Danbooru does
            response = JSONResponse({"success": False, "message": exc.message}, status_code=exc.status)
        else:
            response = render(request, "error.html", _user(request), status=exc.status, message=exc.message)
        if exc.wait:
            response.headers["Retry-After"] = str(exc.wait)
        return response

    @app.exception_handler(RequestValidationError)
    async def unreadable(request: Request, exc: RequestValidationError):
        if _for_software(request):
            return JSONResponse({"error": "That request can't be read."}, status_code=400)
        return render(request, "error.html", _user(request), status=400, message="Something in that form or address can't be read.")

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if _for_software(request):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        message = {"Not Found": "There's nothing at this address.",
                   "Method Not Allowed": "This address can't be opened like that."}.get(exc.detail, exc.detail)
        return render(request, "error.html", _user(request), status=exc.status_code, message=message)

    return app


app = create_app()
