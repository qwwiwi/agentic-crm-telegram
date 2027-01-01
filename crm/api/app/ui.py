"""The CRM screen: the static files of ``crm/ui`` and a read-only bridge to ``/crm/v1``.

  * /ui/…                     the files (CRM_UI_DIR);
  * GET    /api/v1/session    {"signed_in"};
  * POST   /api/v1/session    {"password"} → 204 and a session cookie;
  * DELETE /api/v1/session    logout;
  * GET    /api/v1/crm/…      the same path of ``/crm/v1`` with the owner key added here.

The key never reaches the browser. The bridge is a strict allowlist (``ROUTES``: paths and query
parameters); anything else is a 404 / 422 and is never forwarded. It only reads: people's data is
changed by agents through the API, each with its own key. Every answer is ``no-store``.

The screen is on only when CRM_UI_DIR, CRM_UI_PASSWORD and CRM_UI_KEY are all set. The password is
the simplest honest gate for one owner: put HTTPS in front before opening it to a network.
The one exception is the public demo on invented people (``app.public_demo``): it has no password.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from app import ratelimit
from app.config import Settings, settings

log = logging.getLogger(__name__)
NO_STORE = {"Cache-Control": "no-store"}
COOKIE = "crm_session"
SESSION_S = 7 * 24 * 3600
# Login tries in one window: per address and for all addresses together.
LOGIN_LIMIT, LOGIN_LIMIT_ALL, LOGIN_WINDOW_S = 10, 50, 600.0
MAX_PARAM_LEN = 500
UNAVAILABLE = "Источник CRM недоступен"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_NAME = r"[a-z0-9][a-z0-9_.-]{0,39}"
_PERSON_LIST = frozenset({"owes_reply", "stage", "status", "pay_state", "tag", "temperature",
                          "next_action_due", "promise_due", "lead_channel", "segment",
                          "updated_since", "q", "sort", "limit", "cursor"})
_METRICS = frozenset({"from", "to", "group_by"})


@dataclass(frozen=True)
class Route:
    """One allowed read of /crm/v1: the path pattern and its query parameters."""

    pattern: re.Pattern[str]
    params: frozenset[str] = frozenset()


ROUTES = tuple(Route(re.compile(pattern), params) for pattern, params in (
    (r"agents", frozenset()),
    (r"agents:metrics", _METRICS),
    (rf"agents/{_NAME}", frozenset()),
    (rf"agents/{_NAME}/actions", frozenset({"limit"})),
    (rf"agents/{_NAME}/metrics", _METRICS),
    (r"persons", _PERSON_LIST),
    (rf"persons/{_UUID}", frozenset()),
    (rf"persons/{_UUID}/timeline", frozenset({"kinds", "before", "limit", "full_text"})),
    (rf"persons/{_UUID}/notes", frozenset({"before", "limit"})),
    (r"debts", frozenset({"kinds", "reply_older_than_min", "limit", "cursor"})),
    (r"model", frozenset()),
))


class Login(BaseModel):
    """The owner's password."""

    password: str = Field(min_length=1, max_length=200)


# What the public demo serves of the folder: the page, its styles and its scripts.
_PUBLIC_FILE = re.compile(r"\.|index\.html|css/[\w-]+\.css|js/([\w-]+/)*[\w-]+\.m?js", re.ASCII)


def public_files(folder: Path) -> frozenset[str]:
    """The paths below /ui/ that the public demo serves; "" is the page."""
    paths = (file.relative_to(folder).as_posix() for file in folder.rglob("*") if file.is_file())
    return frozenset({"", *(path for path in paths if _PUBLIC_FILE.fullmatch(path))})


class _Files(StaticFiles):
    """The static files with a strict content policy; a changed file is seen at once."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        """One file, never cached without a revalidation."""
        if settings.public_demo and not _PUBLIC_FILE.fullmatch(path):
            raise HTTPException(404)
        response = await super().get_response(path, scope)
        response.headers.update({"Cache-Control": "no-cache", "Content-Security-Policy": CSP,
                                 "X-Content-Type-Options": "nosniff",
                                 "Referrer-Policy": "no-referrer"})
        return response


def _sign(expires: int, conf: Settings) -> str:
    """The session signature; a new password or key ends every session."""
    secret = hashlib.sha256(f"{conf.ui_password}\0{conf.ui_key}".encode()).digest()
    return hmac.new(secret, str(expires).encode(), hashlib.sha256).hexdigest()


def _signed_in(request: Request) -> bool:
    """A cookie of ours that has not expired, or anybody in the public demo."""
    if settings.public_demo:
        return True
    expires, _, sign = request.cookies.get(COOKIE, "").partition(".")
    if not re.fullmatch(r"[0-9]{1,12}", expires) or int(expires) <= time.time():
        return False
    return hmac.compare_digest(sign.encode(), _sign(int(expires), settings).encode())


router = APIRouter(prefix="/api/v1", include_in_schema=False)


@router.get("/session")
async def session(request: Request) -> JSONResponse:
    """Whether this browser is signed in: the page asks before its first read."""
    demo = {"public_demo": True} if settings.public_demo else {}
    return JSONResponse({"signed_in": _signed_in(request), **demo}, headers=NO_STORE)


@router.post("/session")
async def login(body: Login, request: Request) -> Response:
    """Check the password and open a session: 10 tries per address and 50 from all
    addresses together in 10 minutes."""
    if settings.public_demo:
        raise HTTPException(404, "not found", headers=NO_STORE)
    # The shared key first: a try it refuses creates no per-address entry.
    if ratelimit.hit_all((("ui-login-all", LOGIN_LIMIT_ALL),
                          (f"ui-login:{ratelimit.client_ip(request)}", LOGIN_LIMIT)),
                         LOGIN_WINDOW_S, mandatory=True):
        raise HTTPException(429, "too many attempts", headers=NO_STORE)
    if not hmac.compare_digest(body.password.encode(), settings.ui_password.encode()):
        raise HTTPException(401, "wrong password", headers=NO_STORE)
    expires = int(time.time()) + SESSION_S
    response = Response(status_code=204, headers=NO_STORE)
    response.set_cookie(COOKIE, f"{expires}.{_sign(expires, settings)}", max_age=SESSION_S,
                        httponly=True, samesite="strict", path="/api/v1",
                        secure=request.url.scheme == "https")
    return response


@router.delete("/session")
async def logout() -> Response:
    """Forget the session cookie of this browser."""
    response = Response(status_code=204, headers=NO_STORE)
    response.delete_cookie(COOKIE, path="/api/v1")
    return response


def _params(route: Route, request: Request) -> dict[str, str]:
    """The query, or 422: an unknown, repeated, empty, long or control-character parameter."""
    items = request.query_params.multi_items()
    keys = [key for key, _ in items]
    if len(set(keys)) != len(keys) or not set(keys) <= route.params or any(
            not v or len(v) > MAX_PARAM_LEN or any(ord(c) < 32 for c in v) for _, v in items):
        raise HTTPException(422, "bad query", headers=NO_STORE)
    return dict(items)


@router.get("/crm/{path:path}")
async def crm(path: str, request: Request) -> Response:
    """One read of the signed-in owner, answered by the same application."""
    if not _signed_in(request):
        raise HTTPException(401, "sign in", headers=NO_STORE)
    route = next((r for r in ROUTES if r.pattern.fullmatch(path)), None)
    if route is None:
        raise HTTPException(404, "not found", headers=NO_STORE)
    params = _params(route, request)
    # In the public demo every visitor reads with the same key: the limits of the API have
    # to see who asks, not one local client for all of them.
    client = (ratelimit.client_ip(request), 0) if settings.public_demo else ("127.0.0.1", 123)
    transport = httpx.ASGITransport(app=request.app, raise_app_exceptions=False, client=client)
    async with httpx.AsyncClient(transport=transport, base_url="http://crm.internal") as api:
        got = await api.get(f"/crm/v1/{path}", params=params,
                            headers={"Authorization": f"Bearer {settings.ui_key}"})
    if got.status_code == 200:
        return JSONResponse({"data": got.json(), "generated_at": time.time()}, headers=NO_STORE)
    if got.status_code in (400, 404, 422, 429, 503):
        return JSONResponse(got.json(), status_code=got.status_code, headers=NO_STORE)
    # 401 / 403 here mean the screen's own key is wrong: the reason stays in the log.
    log.warning("ui: the API answered %s: check CRM_UI_KEY", got.status_code)
    return JSONResponse({"detail": UNAVAILABLE}, status_code=502, headers=NO_STORE)


def install(app: FastAPI, conf: Settings) -> bool:
    """Mount the screen when it is configured; False when it stays off."""
    folder = Path(conf.ui_dir) if conf.ui_dir else None
    if folder is None or not (conf.ui_password or conf.public_demo) or not conf.ui_key:
        log.info("ui: off (CRM_UI_DIR, CRM_UI_PASSWORD and CRM_UI_KEY are not all set)")
        return False
    app.include_router(router)

    @app.get("/", include_in_schema=False)
    async def home() -> Response:
        """The address of the server opens the screen."""
        return RedirectResponse("/ui/")

    app.mount("/ui", _Files(directory=folder, html=True), name="ui")
    return True
