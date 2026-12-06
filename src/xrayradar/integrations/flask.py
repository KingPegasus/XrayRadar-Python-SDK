"""
Flask integration for error tracking
"""

from typing import Optional

from ..client import ErrorTracker, resolve_client
from ..models import Request as RequestModel
from ..scrubbing import filter_headers

try:
    from flask import Flask, g, request
    from flask.signals import got_request_exception, request_started
except ImportError:  # pragma: no cover
    Flask = None  # pragma: no cover
    g = None  # pragma: no cover
    request = None  # pragma: no cover
    got_request_exception = None  # pragma: no cover
    request_started = None  # pragma: no cover


class FlaskIntegration:
    """Flask integration for automatic error tracking"""

    def __init__(self, flask_app: Optional[Flask] = None, client: Optional[ErrorTracker] = None):
        """
        Initialize Flask integration

        Args:
            flask_app: Flask app instance (optional, can be set later)
            client: ErrorTracker client instance (optional)
        """
        self.flask_app = flask_app
        self.client: Optional[ErrorTracker] = None

        if flask_app:
            self.init_app(flask_app, client)

    def init_app(self, flask_app: Flask, client: Optional[ErrorTracker] = None) -> None:
        """
        Initialize integration with Flask app

        Args:
            flask_app: Flask app instance
            client: ErrorTracker client instance
        """
        if Flask is None:
            raise ImportError("Flask is not installed")

        self.flask_app = flask_app
        self.client = resolve_client(client)

        # Setup request handlers
        got_request_exception.connect(self._handle_exception, flask_app)
        request_started.connect(self._handle_request_started, flask_app)

        # Close the per-request scope opened in _handle_request_started.
        flask_app.teardown_request(self._handle_request_teardown)
        # Report errors raised in app contexts outside a request (CLI commands,
        # `with app.app_context():` jobs). Request errors are already reported
        # by got_request_exception and are skipped.
        flask_app.teardown_appcontext(self._handle_appcontext_teardown)

    def _handle_request_teardown(self, exc=None):
        """Pop the per-request scope"""
        if g is None or self.client is None:
            return
        tokens = g.get("_xrayradar_scope_tokens")
        if tokens:
            self.client.pop_scope(tokens.pop())

    def _handle_appcontext_teardown(self, exc=None):
        """Report an exception that ended an app context, unless already reported"""
        if exc is None or self.client is None or _was_reported(exc):
            return
        _mark_reported(exc)
        self.client.capture_exception(exc, tags={"framework": "flask"})

    def _handle_request_started(self, sender, **extra):
        """Handle request started signal"""
        if not self.client or not request:
            return

        # Isolate this request's context and breadcrumbs from other requests.
        # Tokens are kept as a stack so two integrations on one app unwind in order.
        if g is not None:
            tokens = g.get("_xrayradar_scope_tokens")
            if tokens is None:
                tokens = []
                g._xrayradar_scope_tokens = tokens
            tokens.append(self.client.push_scope(isolated=True))

        # Add request breadcrumb (query string only with send_default_pii)
        send_pii = bool(getattr(self.client, "send_default_pii", False))
        query_string = request.query_string.decode('utf-8') if request.query_string else None
        self.client.add_breadcrumb(
            message=f"{request.method} {request.path}",
            category="http",
            data={
                "method": request.method,
                "url": request.url if send_pii else request.url.split("?", 1)[0],
                "path": request.path,
                "query_string": query_string if send_pii else None,
            }
        )

        # Set request context
        headers = dict(request.headers)
        # Filter sensitive headers
        filtered_headers = filter_headers(headers)

        request_context = RequestModel(
            url=request.url,
            method=request.method,
            headers=filtered_headers,
            query_string=request.query_string.decode(
                'utf-8') if request.query_string else None,
            env={
                'REMOTE_ADDR': request.remote_addr,
                'SERVER_NAME': request.host,
                'SERVER_PORT': str(request.environ.get('SERVER_PORT', '80')),
            }
        )

        self.client.set_context("request", {
            "url": request_context.url,
            "method": request_context.method,
            "headers": request_context.headers,
            "query_string": request_context.query_string,
            "env": request_context.env,
        })

    def _handle_exception(self, sender, exception, **extra):
        """Handle exception signal"""
        if not self.client:
            return

        # Extract request information
        request_data = {}
        if request:
            headers = dict(request.headers)
            filtered_headers = filter_headers(headers)

            request_data = {
                "url": request.url,
                "method": request.method,
                "headers": filtered_headers,
                "query_string": request.query_string.decode('utf-8') if request.query_string else None,
                "remote_addr": request.remote_addr,
            }

        # Capture exception with request context
        _mark_reported(exception)
        self.client.capture_exception(
            exception,
            request=request_data,
            tags={"framework": "flask"},
        )


def _mark_reported(exc: BaseException) -> None:
    try:
        exc.__xrayradar_reported__ = True  # type: ignore[attr-defined]
    except Exception:  # pragma: no cover - exceptions with __slots__
        pass  # nosec B110


def _was_reported(exc: BaseException) -> bool:
    return bool(getattr(exc, "__xrayradar_reported__", False))


# Convenience function for easy setup
def init_flask_integration(flask_app: Flask, client: Optional[ErrorTracker] = None) -> FlaskIntegration:
    """
    Initialize Flask integration

    Args:
        flask_app: Flask app instance
        client: ErrorTracker client instance

    Returns:
        FlaskIntegration instance
    """
    integration = FlaskIntegration(flask_app, client)
    return integration
