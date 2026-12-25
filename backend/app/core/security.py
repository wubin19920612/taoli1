import hmac
import ipaddress
import re
import time

from fastapi import HTTPException, Request
from starlette.responses import JSONResponse

from app.core.totp import decode_secret

COOKIE_NAME = "taoli1_session"
PUBLIC_API_ROUTES = frozenset({
    ("GET", "/api/health"), ("GET", "/api/health/live"),
    ("GET", "/api/health/ready"), ("GET", "/api/features"),
    ("POST", "/api/auth/login"),
})


def constant_time_equal(expected: str, provided: str) -> bool:
    return hmac.compare_digest(expected.encode("utf-8", errors="surrogatepass"),
                               provided.encode("utf-8", errors="surrogatepass"))


def auth_configured(settings) -> bool:
    if not settings.dashboard_password:
        return False
    try:
        decode_secret(settings.dashboard_totp_secret)
    except ValueError:
        return False
    return True


def development_bypass(settings) -> bool:
    return (settings.environment.strip().lower() in {"test", "local", "development"}
            and settings.dashboard_auth_disabled)


def client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return "unknown"
    try:
        trusted = any(address in ipaddress.ip_network(item.strip(), strict=False)
                      for item in request.app.state.settings.trusted_proxy_ips.split(",") if item.strip())
    except ValueError:
        trusted = False
    if trusted:
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
        try:
            return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return str(address)


def browser_label(request: Request) -> str:
    # Never persist or notify arbitrary header text (it can contain credentials).
    ua = request.headers.get("user-agent", "")[:2048]
    browser = next((label for marker, label in (
        ("Edg/", "Edge"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"),
        ("Safari/", "Safari"),) if marker in ua), "Unknown browser")
    platform = next((label for marker, label in (
        ("Android", "Android"), ("iPhone", "iOS"), ("iPad", "iOS"),
        ("Windows", "Windows"), ("Macintosh", "macOS"), ("Linux", "Linux"),
    ) if marker in ua), "Unknown platform")
    return f"{browser} / {platform}"


_INBOX_ITEM_PATH = re.compile(r"/api/mobile/inbox/[0-9a-fA-F-]{36}")
_MOBILE_DRAFT_CONFIRM_PATH = re.compile(r"/api/mobile/astro/drafts/[0-9a-fA-F]{16}/confirm")


def _mobile_route(request: Request) -> bool:
    path = request.url.path
    if request.method == "GET":
        return path.startswith("/api/mobile/") or path == "/api/health" or path.startswith("/api/health/")
    # P25 share inbox: low-risk personal notes, no trading effect.
    if request.method == "DELETE" and _INBOX_ITEM_PATH.fullmatch(path):
        return True
    if request.method == "POST" and _MOBILE_DRAFT_CONFIRM_PATH.fullmatch(path):
        return True
    return (request.method, path) in {
        ("POST", "/api/auth/logout"),
        ("POST", "/api/mobile/pins"),
        ("POST", "/api/mobile/price-watch"),
        ("POST", "/api/mobile/eqn-news/settings"),
        ("POST", "/api/mobile/range-backtest"),
        ("POST", "/api/mobile/push/register"),
        ("DELETE", "/api/mobile/push/register"),
        ("POST", "/api/mobile/push/test"),
        ("POST", "/api/mobile/ops/devices"),
        ("POST", "/api/mobile/ops/devices/revoke"),
        ("POST", "/api/mobile/ops/challenge"),
        ("POST", "/api/mobile/ops/unlock"),
        ("POST", "/api/mobile/ops/lock"),
        ("POST", "/api/mobile/ops/settings"),
        ("POST", "/api/mobile/ops/kill"),
        ("POST", "/api/mobile/cards/control"),
        ("POST", "/api/mobile/cards/params"),
        ("POST", "/api/mobile/astro/drafts/preview"),
        ("POST", "/api/mobile/triage/mute"),
        ("POST", "/api/mobile/triage/mutes/remove"),
        ("POST", "/api/mobile/triage/pinned-routes"),
        ("POST", "/api/mobile/triage/drafts/clear-finished"),
        ("POST", "/api/mobile/inbox"),
    }


async def _read_session(request: Request):
    store = getattr(request.app.state, "auth_store", None)
    try:
        current = await store.authenticate(request.cookies.get(COOKIE_NAME), time.time()) if store else None
    except Exception:
        raise HTTPException(503, "Authentication unavailable") from None
    if current and current[1] != "full" and not _mobile_route(request):
        raise HTTPException(403, "手机只读会话无权访问")
    return current


class SessionScopeMiddleware:
    """Apply the same session guard to public docs, redirects and method mismatches."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            request = Request(scope)
            if COOKIE_NAME in request.cookies and not _mobile_route(request):
                try:
                    request.state.initial_session = await _read_session(request)
                except HTTPException as exc:
                    response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
                    await response(scope, receive, send)
                    return
        await self.app(scope, receive, send)


async def require_dashboard_password(request: Request) -> None:
    """Retained import name for the central route matrix; no password headers."""
    if (request.method, request.url.path) in PUBLIC_API_ROUTES:
        return
    # Astro 草案路由族严格双层鉴权：
    # - POST /api/astro/drafts 仅放行受限 X-Draft-Token（零执行权）或完整认证；
    # - GET /api/astro/drafts* 与 POST /api/astro/drafts/*/confirm 严禁开发免登与 X-Draft-Token。
    if request.url.path == "/api/astro/drafts" or request.url.path.startswith("/api/astro/drafts/"):
        if request.method == "POST" and request.url.path == "/api/astro/drafts":
            provided_draft = request.headers.get("x-draft-token")
            if provided_draft is not None:
                expected_draft = getattr(request.app.state.settings, "astro_draft_ingest_token", "")
                if expected_draft and constant_time_equal(expected_draft, provided_draft):
                    return
                raise HTTPException(401, "Invalid draft ingest token")
        await require_authentication(request, allow_development_bypass=False, use_initial_session=True)
        return
    # Web Astro 卡片管控路由族：全接口（含只读）强制完整登录会话，拒绝静态 X-API-Token 与开发免登。
    if request.url.path == "/api/astro/cards" or request.url.path.startswith("/api/astro/cards/"):
        await require_authentication(
            request,
            session_only=True,
            allow_development_bypass=False,
            use_initial_session=True,
        )
        return
    await require_authentication(request, use_initial_session=True)


async def require_authentication(request: Request, *, session_only=False, allow_development_bypass=True,
                                 use_initial_session=False) -> None:
    settings = request.app.state.settings
    if not session_only and allow_development_bypass and development_bypass(settings):
        return
    if not auth_configured(settings):
        raise HTTPException(401, "Authentication required")
    api_token = settings.dashboard_api_token
    if (not session_only and len(api_token) == 64
            and not constant_time_equal(api_token, settings.dashboard_password)
            and constant_time_equal(api_token, request.headers.get("x-api-token", ""))):
        return
    # SSE calls without this flag so each snapshot observes revocations.
    if use_initial_session and hasattr(request.state, "initial_session"):
        current = request.state.initial_session
    else:
        current = await _read_session(request)
    if not current:
        raise HTTPException(401, "Authentication required")
    request.state.auth_session_hash = current[0]


async def require_session(request: Request) -> None:
    await require_authentication(request, session_only=True, use_initial_session=True)
