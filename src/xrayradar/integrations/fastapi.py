"""
FastAPI / Starlette integration for error tracking

The integration adds a pure ASGI middleware. It does not register exception
handlers, so the app's own handlers (and FastAPI's defaults for HTTPException
and RequestValidationError) keep working: a 404 stays a 404 and a 422 stays a
422. Unhandled exceptions are captured and re-raised unchanged.

Each request runs in its own scope (see ``ErrorTracker.new_scope``), so request
data, user and breadcrumbs never leak between concurrent requests.
"""

from typing import Any, Awaitable, Callable, Dict, MutableMapping, Optional
from urllib.parse import urlsplit

from ..client import ErrorTracker, resolve_client
from ..models import Level
from ..scrubbing import filter_headers

try:
    from fastapi import FastAPI
except ImportError:  # pragma: no cover
    FastAPI = None  # pragma: no cover

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def _request_info(scope: Scope) -> Dict[str, Any]:
    """Build request context data from an ASGI scope."""
    headers: Dict[str, str] = {}
    for raw_name, raw_value in scope.get("headers") or []:
        name = raw_name.decode("latin-1")
        value = raw_value.decode("latin-1")
        headers[name] = f"{headers[name]}, {value}" if name in headers else value

    scheme = scope.get("scheme") or "http"
    host = headers.get("host")
    server = scope.get("server")
    if not host:
        if server:
            host = f"{server[0]}:{server[1]}" if server[1] else str(server[0])
        else:
            host = "localhost"

    root_path = scope.get("root_path") or ""
    path = scope.get("path") or "/"
    if root_path and not (path == root_path or path.startswith(root_path.rstrip("/") + "/")):
        path = root_path + path

    query_string = (scope.get("query_string") or b"").decode("latin-1") or None
    url = f"{scheme}://{host}{path}"
    if query_string:
        url = f"{url}?{query_string}"

    try:
        server_name = urlsplit(f"//{host}").hostname or host
    except ValueError:
        server_name = host

    client = scope.get("client")
    return {
        "url": url,
        "path": path,
        "method": scope.get("method") or ("WEBSOCKET" if scope.get("type") == "websocket" else "GET"),
        "headers": filter_headers(headers),
        "query_string": query_string,
        "env": {
            "REMOTE_ADDR": client[0] if client else "unknown",
            "SERVER_NAME": server_name,
            "SERVER_PORT": str(server[1]) if server and server[1] else ("443" if scheme in ("https", "wss") else "80"),
        },
    }


class XrayRadarMiddleware:
    """Pure ASGI middleware that reports unhandled exceptions.

    Args:
        app: The wrapped ASGI app
        client: ErrorTracker to report to (defaults to the singleton)
        capture_server_errors: Also report responses with status >= 500 that were
            produced without an unhandled exception (e.g. ``HTTPException(503)``).
            Client errors (4xx) are never reported.
    """

    def __init__(self, app: ASGIApp, client: Optional[ErrorTracker] = None,
                 capture_server_errors: bool = False):
        self.app = app
        self.client = resolve_client(client)
        self.capture_server_errors = capture_server_errors

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        client = self.client
        if scope.get("type") not in ("http", "websocket") or client is None:
            await self.app(scope, receive, send)
            return

        token = client.push_scope(isolated=True)
        try:
            info = _request_info(scope)
            send_pii = bool(getattr(client, "send_default_pii", False))
            client.add_breadcrumb(
                message=f"{info['method']} {info['path']}",
                category="http",
                type="http",
                data={
                    "method": info["method"],
                    "url": info["url"] if send_pii else info["url"].split("?", 1)[0],
                    "path": info["path"],
                    "query_string": info["query_string"] if send_pii else None,
                },
            )
            client.set_context("request", {
                "url": info["url"],
                "method": info["method"],
                "headers": info["headers"],
                "query_string": info["query_string"],
                "env": info["env"],
            })

            status: Dict[str, int] = {}

            async def send_wrapper(message: Message) -> None:
                if message.get("type") == "http.response.start":
                    status["code"] = int(message.get("status", 0))
                await send(message)

            try:
                await self.app(scope, receive, send_wrapper)
            except Exception as exc:
                client.capture_exception(exc, tags={"framework": "fastapi"})
                raise

            code = status.get("code", 0)
            if self.capture_server_errors and code >= 500:
                client.capture_message(
                    f"HTTP {code}: {info['method']} {info['path']}",
                    level=Level.ERROR,
                    tags={"framework": "fastapi", "http_status": str(code)},
                )
        finally:
            client.pop_scope(token)


# Backwards-compatible name.
ErrorTrackerMiddleware = XrayRadarMiddleware


class FastAPIIntegration:
    """FastAPI integration for automatic error tracking

    Usage::

        app = FastAPI()
        tracker = ErrorTracker(dsn="...")
        FastAPIIntegration(app, tracker)
    """

    def __init__(self, fastapi_app: Optional[Any] = None,
                 client: Optional[ErrorTracker] = None,
                 capture_server_errors: bool = False):
        """
        Initialize FastAPI integration

        Args:
            fastapi_app: FastAPI app instance (optional, can be set later via init_app)
            client: ErrorTracker client instance (defaults to the singleton)
            capture_server_errors: Also report 5xx responses that were not caused
                by an unhandled exception
        """
        self.fastapi_app = fastapi_app
        self.client: Optional[ErrorTracker] = client
        self.capture_server_errors = capture_server_errors

        if fastapi_app is not None:
            self.init_app(fastapi_app, client)

    def init_app(self, fastapi_app: Any, client: Optional[ErrorTracker] = None,
                 capture_server_errors: Optional[bool] = None) -> None:
        """
        Initialize integration with FastAPI app

        Args:
            fastapi_app: FastAPI (or Starlette) app instance
            client: ErrorTracker client instance
            capture_server_errors: Override the constructor's setting
        """
        if FastAPI is None:
            raise ImportError("FastAPI is not installed")

        self.fastapi_app = fastapi_app
        self.client = resolve_client(client or self.client)
        if capture_server_errors is not None:
            self.capture_server_errors = capture_server_errors

        fastapi_app.add_middleware(
            XrayRadarMiddleware,
            client=self.client,
            capture_server_errors=self.capture_server_errors,
        )


# Convenience function for easy setup
def init_fastapi_integration(fastapi_app: Any, client: Optional[ErrorTracker] = None,
                             capture_server_errors: bool = False) -> FastAPIIntegration:
    """
    Initialize FastAPI integration

    Args:
        fastapi_app: FastAPI app instance
        client: ErrorTracker client instance
        capture_server_errors: Also report 5xx responses without an exception

    Returns:
        FastAPIIntegration instance
    """
    return FastAPIIntegration(fastapi_app, client, capture_server_errors=capture_server_errors)
