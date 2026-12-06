"""
Main client for the error tracking SDK
"""

import atexit
from contextlib import contextmanager
import contextvars
import copy
from datetime import datetime, timezone
import logging
import os
import random
import sys
import threading
from typing import Any, Callable, Dict, Iterator, List, Optional, Union
import uuid
import weakref

from .models import Breadcrumb, Context, Event, Level, Request, User
from .scrubbing import filter_headers, scrub_text
from .transport import (
    DEFAULT_QUEUE_SIZE,
    BackgroundTransport,
    DebugTransport,
    HttpTransport,
    NullTransport,
    Transport,
)


def _safe_copy(value: Any) -> Any:
    """Deep-copy a value, falling back to a shallow copy for uncopyable objects."""
    try:
        return copy.deepcopy(value)
    except Exception:
        try:
            return copy.copy(value)
        except Exception:
            return value


def _coerce_level(level: Union[Level, str, None], default: Level = Level.ERROR) -> Level:
    """Accept Level members or their string values ("warning", "ERROR", ...)."""
    if isinstance(level, Level):
        return level
    if isinstance(level, str):
        try:
            return Level(level.lower())
        except ValueError:
            logging.getLogger(__name__).warning(
                "xrayradar: unknown level %r, using %s", level, default.value)
    return default


class Scope:
    """Per-request / per-task state: user, request, tags, extra and breadcrumbs.

    Scopes live in a ``contextvars.ContextVar``, so concurrent threads and asyncio
    tasks each see their own scope. Integrations open one per request with
    ``ErrorTracker.new_scope()``.
    """

    def __init__(self, max_breadcrumbs: int = 100):
        self.max_breadcrumbs = max_breadcrumbs
        self.user: Optional[User] = None
        self.request: Optional[Request] = None
        self.tags: Dict[str, str] = {}
        self.extra: Dict[str, Any] = {}
        self._breadcrumbs: List[Breadcrumb] = []
        self._lock = threading.Lock()

    def add_breadcrumb(self, breadcrumb: Breadcrumb) -> None:
        with self._lock:
            self._breadcrumbs.append(breadcrumb)
            if len(self._breadcrumbs) > self.max_breadcrumbs:
                self._breadcrumbs = self._breadcrumbs[-self.max_breadcrumbs:]

    def get_breadcrumbs(self) -> List[Breadcrumb]:
        with self._lock:
            return list(self._breadcrumbs)

    def clear_breadcrumbs(self) -> None:
        with self._lock:
            self._breadcrumbs.clear()

    def fork(self) -> "Scope":
        """Return a new scope that starts with a copy of this scope's data."""
        child = Scope(self.max_breadcrumbs)
        child.user = _safe_copy(self.user)
        child.request = _safe_copy(self.request)
        child.tags = dict(self.tags)
        child.extra = _safe_copy(self.extra)
        child._breadcrumbs = self.get_breadcrumbs()
        return child


_current_scope: "contextvars.ContextVar[Optional[Scope]]" = contextvars.ContextVar(
    "xrayradar_scope", default=None)


_atexit_registered = False
_atexit_lock = threading.Lock()


def _close_at_exit() -> None:
    """Close the live tracker once at interpreter exit."""
    ref = ErrorTracker._instance_ref
    client = ref() if ref else None
    if client is not None:
        client.close()


def _register_atexit_once() -> None:
    global _atexit_registered
    with _atexit_lock:
        if not _atexit_registered:
            atexit.register(_close_at_exit)
            _atexit_registered = True


def _close_weak_client(client_ref: "weakref.ReferenceType[ErrorTracker]") -> None:
    client = client_ref()
    if client is not None:
        client.close()


class ErrorTracker:
    """Main error tracking client"""

    _instance_ref: Optional["weakref.ReferenceType[ErrorTracker]"] = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        """Singleton pattern implementation"""
        inst = cls._instance_ref() if cls._instance_ref else None
        if inst is None:
            with cls._lock:
                inst = cls._instance_ref() if cls._instance_ref else None
                if inst is None:
                    inst = super().__new__(cls)
                    cls._instance_ref = weakref.ref(inst)
        return inst

    def __init__(
        self,
        dsn: Optional[str] = None,
        debug: bool = False,
        environment: Optional[str] = None,
        release: Optional[str] = None,
        server_name: Optional[str] = None,
        sample_rate: float = 1.0,
        max_breadcrumbs: int = 100,
        before_send: Optional[Callable[[Event], Optional[Event]]] = None,
        transport: Optional[Transport] = None,
        auto_enabling_integrations: bool = True,
        send_default_pii: bool = False,
        queue_size: int = DEFAULT_QUEUE_SIZE,
        **kwargs,
    ):
        """
        Initialize the error tracker client

        Args:
            dsn: Data Source Name for connecting to the server
            debug: Enable debug mode (prints to console instead of sending)
            environment: Environment name (e.g., "production", "development")
            release: Release version
            server_name: Server name
            sample_rate: Sampling rate (0.0 to 1.0)
            max_breadcrumbs: Maximum number of breadcrumbs to keep
            before_send: Callback to modify events before sending
            transport: Custom transport implementation (used as-is, not queued)
            auto_enabling_integrations: Whether to auto-enable framework integrations.
                When True and a DSN is set, ``sys.excepthook`` is replaced so uncaught
                exceptions are reported.
            send_default_pii: Send PII (IP addresses, query strings, auth headers,
                request bodies, unscrubbed exception text). Default False.
            queue_size: Max events buffered for the background sender (DSN only).
            **kwargs: Passed to HttpTransport: auth_token, timeout (default 5s),
                verify_ssl, max_payload_size.
        """
        # Reconfigure singleton on every init call (tests expect independent configs
        # across instantiations while still using the singleton instance).
        self._lock = threading.Lock()

        # Configuration
        self.dsn = dsn
        self.debug = debug
        self.environment = environment or os.getenv(
            "XRAYRADAR_ENVIRONMENT", "development")
        self.release = release or os.getenv("XRAYRADAR_RELEASE")
        self.server_name = server_name or os.getenv(
            "XRAYRADAR_SERVER_NAME", os.uname().nodename if hasattr(os, 'uname') else "unknown")
        self.sample_rate = max(0.0, min(1.0, sample_rate))
        self.max_breadcrumbs = max_breadcrumbs
        self.before_send = before_send
        self.auto_enabling_integrations = auto_enabling_integrations
        self.send_default_pii = send_default_pii or os.getenv(
            "XRAYRADAR_SEND_DEFAULT_PII", ""
        ).lower() in ("true", "1", "yes")

        # State
        old_transport = getattr(self, "_transport", None)
        self._enabled = bool(dsn or debug or transport)
        self._breadcrumbs: List[Breadcrumb] = []
        self._context = Context()
        self._logger = logging.getLogger(__name__)

        # Initialize transport
        if transport:
            self._transport = transport
        elif debug:
            self._transport = DebugTransport()
        elif dsn:
            self._transport = BackgroundTransport(
                HttpTransport(dsn, **kwargs), queue_size=queue_size)
        else:
            self._transport = NullTransport()

        # Re-initialising the singleton: stop the previous background sender.
        if isinstance(old_transport, BackgroundTransport) and old_transport is not self._transport:
            old_transport.close()

        # Set default context
        self._context.environment = self.environment
        self._context.release = self.release
        self._context.server_name = self.server_name

        # Setup global exception handler
        if self._enabled and self.auto_enabling_integrations and self.dsn:
            self._setup_global_exception_handler()

        # Register cleanup (once per process; closes whichever tracker is live)
        _register_atexit_once()

    def _setup_global_exception_handler(self):
        """Setup global exception handler for uncaught exceptions"""
        def handle_exception(exc_type, exc_value, exc_traceback):
            if issubclass(exc_type, KeyboardInterrupt):
                # Don't capture KeyboardInterrupt
                sys.__excepthook__(exc_type, exc_value, exc_traceback)
                return

            self.capture_exception(exc_value)
            sys.__excepthook__(exc_type, exc_value, exc_traceback)

        sys.excepthook = handle_exception

    def is_enabled(self) -> bool:
        """Check if the client is enabled"""
        return self._enabled

    def capture_exception(
        self,
        exception: Optional[BaseException] = None,
        level: Union[Level, str] = Level.ERROR,
        message: Optional[str] = None,
        **extra_context,
    ) -> Optional[str]:
        """
        Capture an exception

        Args:
            exception: Exception to capture (if None, uses current exception)
            level: Error level
            message: Custom message
            **extra_context: Additional context data

        Returns:
            Event ID if captured, None otherwise
        """
        if not self._enabled:
            return None

        # Sample events
        if not self._should_sample():
            return None

        # Get current exception if none provided
        if exception is None:
            exc_info = sys.exc_info()
            if exc_info[0] is None:
                raise ValueError(
                    "No exception provided and no current exception in context. "
                    "Either provide an exception object or call capture_exception() "
                    "from within an except block.")
            exception = exc_info[1]

        event = Event.from_exception(
            exception, _coerce_level(level), message,
            self._build_context(extra_context))
        event.breadcrumbs = self._current_breadcrumbs()
        if not event.fingerprint:
            event.fingerprint = self._generate_fingerprint(event)
        return self._send(event)

    def capture_message(
        self,
        message: str,
        level: Union[Level, str] = Level.ERROR,
        **extra_context,
    ) -> Optional[str]:
        """
        Capture a message

        Args:
            message: Message to capture
            level: Error level
            **extra_context: Additional context data

        Returns:
            Event ID if captured, None otherwise
        """
        if not self._enabled:
            return None

        # Sample events
        if not self._should_sample():
            return None

        event = Event(
            event_id=str(uuid.uuid4()),
            timestamp=datetime.now(timezone.utc),
            level=_coerce_level(level),
            message=message,
            contexts=self._build_context(extra_context),
        )
        event.breadcrumbs = self._current_breadcrumbs()
        event.fingerprint = [message]
        return self._send(event)

    def _send(self, event: Event) -> Optional[str]:
        """Run before_send, sanitize and hand the event to the transport."""
        if self.before_send:
            try:
                event = self.before_send(event)
                if event is None:
                    return None
            except Exception as e:
                self._logger.error(f"Error in before_send callback: {e}")
                return None

        # Send event
        try:
            event_data = self._sanitize_event_data(event.to_dict())
            self._transport.send_event(event_data)
            return event.event_id
        except Exception as e:
            self._logger.error(f"Failed to send event: {e}")
            return None

    # -- scopes -----------------------------------------------------------

    def push_scope(self, isolated: bool = False) -> "contextvars.Token[Optional[Scope]]":
        """Activate a new scope in the current context; pass the token to pop_scope().

        By default the new scope starts with a copy of the active scope's data
        (user, request, tags, extra, breadcrumbs), so changes inside it don't leak
        out but the surrounding request context is kept. ``isolated=True`` starts
        from an empty scope; integrations use it for each incoming request.
        """
        parent = None if isolated else _current_scope.get()
        scope = parent.fork() if parent is not None else Scope(self.max_breadcrumbs)
        return _current_scope.set(scope)

    def pop_scope(self, token: "contextvars.Token[Optional[Scope]]") -> None:
        """Restore the scope that was active before push_scope()."""
        try:
            _current_scope.reset(token)
        except (ValueError, RuntimeError):
            # Token created in a different context, or already used: just drop
            # the scope here.
            _current_scope.set(None)

    @contextmanager
    def new_scope(self, isolated: bool = False) -> Iterator[Scope]:
        """Isolate user/request/tags/extra/breadcrumbs changes for a block of work.

        The block starts with a copy of the surrounding scope (pass
        ``isolated=True`` to start empty); changes made inside it are discarded
        when it exits.

        Example::

            with tracker.new_scope():
                tracker.set_user(id="42")
                handle_job()
        """
        token = self.push_scope(isolated=isolated)
        try:
            scope = _current_scope.get()
            assert scope is not None  # nosec B101
            yield scope
        finally:
            self.pop_scope(token)

    def get_scope(self) -> Optional[Scope]:
        """Return the active scope, or None if no scope is open."""
        return _current_scope.get()

    def _build_context(self, extra_context: Optional[Dict[str, Any]] = None) -> Context:
        """Build a private Context for one event: global state + scope + call extras."""
        with self._lock:
            base = self._context
            ctx = Context(
                user=_safe_copy(base.user),
                request=_safe_copy(base.request),
                tags=dict(base.tags),
                extra=_safe_copy(base.extra),
                server_name=base.server_name,
                release=base.release,
                environment=base.environment,
            )
        scope = _current_scope.get()
        if scope is not None:
            if scope.user is not None:
                ctx.user = _safe_copy(scope.user)
            if scope.request is not None:
                ctx.request = _safe_copy(scope.request)
            ctx.tags.update(scope.tags)
            ctx.extra.update(_safe_copy(scope.extra))
        if extra_context:
            extra_context = dict(extra_context)
            tags = extra_context.pop("tags", None)
            if isinstance(tags, dict):
                ctx.tags.update(
                    {str(k): str(v) for k, v in tags.items() if v is not None})
            elif tags is not None:
                extra_context["tags"] = tags
            ctx.extra.update(_safe_copy(extra_context))
        return ctx

    def _current_breadcrumbs(self) -> List[Breadcrumb]:
        scope = _current_scope.get()
        if scope is not None:
            return scope.get_breadcrumbs()
        with self._lock:
            return list(self._breadcrumbs)

    # -- context mutators ---------------------------------------------------

    def add_breadcrumb(
        self,
        message: str,
        category: Optional[str] = None,
        level: Optional[Union[Level, str]] = None,
        data: Optional[Dict[str, Any]] = None,
        timestamp: Optional[datetime] = None,
        type: Optional[str] = None,
    ) -> None:
        """
        Add a breadcrumb to the context

        Args:
            message: Breadcrumb message
            category: Breadcrumb category
            level: Breadcrumb level
            data: Additional data
            timestamp: Timestamp (defaults to now)
            type: Breadcrumb type (default, http, navigation, ui, console, error, query, user)
        """
        if not self._enabled:
            return

        breadcrumb = Breadcrumb(
            timestamp=timestamp or datetime.now(timezone.utc),
            message=message,
            category=category,
            level=_coerce_level(level) if level is not None else None,
            data=data or {},
            type=type,
        )

        scope = _current_scope.get()
        if scope is not None:
            scope.add_breadcrumb(breadcrumb)
            return

        with self._lock:
            self._breadcrumbs.append(breadcrumb)
            # Keep only the most recent breadcrumbs
            if len(self._breadcrumbs) > self.max_breadcrumbs:
                self._breadcrumbs = self._breadcrumbs[-self.max_breadcrumbs:]

    # set_user / set_tag / set_extra / set_context write to the active scope when
    # one is open (e.g. inside a request), otherwise to the process-wide context.

    def set_user(self, **user_data) -> None:
        """Set user context"""
        if not self._enabled:
            return

        user = User(**user_data)
        scope = _current_scope.get()
        if scope is not None:
            scope.user = user
        else:
            with self._lock:
                self._context.user = user

    def set_tag(self, key: str, value: str) -> None:
        """Set a tag"""
        if not self._enabled:
            return

        scope = _current_scope.get()
        if scope is not None:
            scope.tags[key] = value
        else:
            with self._lock:
                self._context.tags[key] = value

    def set_extra(self, key: str, value: Any) -> None:
        """Set extra context data"""
        if not self._enabled:
            return

        scope = _current_scope.get()
        if scope is not None:
            scope.extra[key] = value
        else:
            with self._lock:
                self._context.extra[key] = value

    def set_context(self, context_type: str, context_data: Dict[str, Any]) -> None:
        """Set context data"""
        if not self._enabled:
            return

        scope = _current_scope.get()
        if context_type == "user":
            user = User(**context_data)
            if scope is not None:
                scope.user = user
            else:
                with self._lock:
                    self._context.user = user
        elif context_type == "request":
            req = Request(**context_data)
            if scope is not None:
                scope.request = req
            else:
                with self._lock:
                    self._context.request = req
        else:
            if scope is not None:
                scope.extra[context_type] = context_data
            else:
                with self._lock:
                    self._context.extra[context_type] = context_data

    def clear_breadcrumbs(self) -> None:
        """Clear breadcrumbs of the active scope (or the global ones if none is open)"""
        scope = _current_scope.get()
        if scope is not None:
            scope.clear_breadcrumbs()
            return
        with self._lock:
            self._breadcrumbs.clear()

    def flush(self, timeout: Optional[float] = None) -> Optional[bool]:
        """Wait for queued events to be sent.

        Args:
            timeout: Max seconds to wait; None waits until the queue is empty.

        Returns:
            For the background HTTP transport, True if everything was sent and
            False on timeout. Other transports return None.
        """
        if self._transport:
            return self._transport.flush(timeout)
        return None

    def close(self, timeout: Optional[float] = 2.0) -> None:
        """Flush pending events (up to ``timeout`` seconds in total) and release resources"""
        transport = self._transport
        if isinstance(transport, BackgroundTransport):
            # Flushes, stops the worker and closes the HTTP session within ``timeout``.
            transport.close(timeout=timeout)
            return
        self.flush(timeout)
        close = getattr(transport, "close", None)
        if callable(close):
            close()

    def _sanitize_event_data(self, event_data: Dict[str, Any]) -> Dict[str, Any]:
        """Sanitize event data based on privacy settings."""
        if self.send_default_pii:
            return event_data

        sanitized = dict(event_data)
        contexts = sanitized.get("contexts") or {}

        # Keep explicitly-set user context, but strip sensitive fields by default.
        user_ctx = contexts.get("user")
        if isinstance(user_ctx, dict):
            user_ctx = dict(user_ctx)
            user_ctx.pop("ip_address", None)
            contexts["user"] = user_ctx
        else:
            contexts["user"] = None

        # Sanitize request context.
        request_ctx = contexts.get("request")
        if isinstance(request_ctx, dict):
            url = request_ctx.get("url")
            if isinstance(url, str):
                request_ctx["url"] = url.split("?", 1)[0]

            headers = request_ctx.get("headers")
            if isinstance(headers, dict):
                request_ctx["headers"] = self._filter_headers(headers)

            request_ctx["query_string"] = None
            request_ctx["data"] = None

            env = request_ctx.get("env")
            if isinstance(env, dict):
                env = dict(env)
                env.pop("REMOTE_ADDR", None)
                request_ctx["env"] = env

            # Some integrations pass remote_addr directly.
            request_ctx.pop("remote_addr", None)
            contexts["request"] = request_ctx

        # Many call-sites pass request/user through extra context (e.g. capture_exception(request=...)).
        extra = contexts.get("extra")
        if isinstance(extra, dict):
            extra = dict(extra)

            if isinstance(extra.get("user"), dict):
                extra.pop("user", None)

            extra_request = extra.get("request")
            if isinstance(extra_request, dict):
                extra_request = dict(extra_request)

                url = extra_request.get("url")
                if isinstance(url, str):
                    extra_request["url"] = url.split("?", 1)[0]

                headers = extra_request.get("headers")
                if isinstance(headers, dict):
                    extra_request["headers"] = self._filter_headers(headers)

                extra_request["query_string"] = None
                extra_request.pop("remote_addr", None)
                extra_request.pop("data", None)
                extra["request"] = extra_request

            contexts["extra"] = extra

        sanitized["contexts"] = contexts

        # Scrub values that databases echo into error messages.
        if isinstance(sanitized.get("message"), str):
            sanitized["message"] = scrub_text(sanitized["message"])
        exc = sanitized.get("exception")
        if isinstance(exc, dict):
            for value in exc.get("values") or []:
                if isinstance(value, dict) and isinstance(value.get("value"), str):
                    value["value"] = scrub_text(value["value"])

        fingerprint = sanitized.get("fingerprint")
        if isinstance(fingerprint, list):
            sanitized["fingerprint"] = [
                scrub_text(f) if isinstance(f, str) else f for f in fingerprint]

        # Breadcrumbs (e.g. the HTTP breadcrumb each integration records) can
        # carry the same URLs and query strings as the request context.
        breadcrumbs = sanitized.get("breadcrumbs")
        if isinstance(breadcrumbs, list):
            sanitized["breadcrumbs"] = [
                self._sanitize_breadcrumb(crumb) for crumb in breadcrumbs]
        return sanitized

    @staticmethod
    def _strip_url_query(url: str) -> str:
        """Drop the query string and fragment from a URL."""
        return url.split("#", 1)[0].split("?", 1)[0]

    def _sanitize_breadcrumb(self, crumb: Any) -> Any:
        if not isinstance(crumb, dict):
            return crumb
        crumb = dict(crumb)
        if isinstance(crumb.get("message"), str):
            crumb["message"] = scrub_text(crumb["message"])
        data = crumb.get("data")
        if isinstance(data, dict):
            data = dict(data)
            if isinstance(data.get("url"), str):
                data["url"] = self._strip_url_query(data["url"])
            if "query_string" in data:
                data["query_string"] = None
            crumb["data"] = data
        return crumb

    def _filter_headers(self, headers: Dict[str, Any]) -> Dict[str, Any]:
        """Drop credential and client-IP headers (used when send_default_pii is off)."""
        return filter_headers(headers, drop_ip=True)

    def _should_sample(self) -> bool:
        """Check if the event should be sampled"""
        if self.sample_rate >= 1.0:
            return True
        return random.random() < self.sample_rate  # nosec B311

    def _generate_fingerprint(self, event: Event) -> List[str]:
        """Generate fingerprint for event"""
        if event.exception:
            # Use exception type and module for fingerprint
            fingerprint = [event.exception.type]
            if event.exception.module:
                fingerprint.append(event.exception.module)

            # Frames are ordered innermost first. Group by the innermost in-app
            # frame so errors raised inside libraries group by the calling code.
            frames = event.exception.stacktrace
            if frames:
                frame = next((f for f in frames if getattr(f, "in_app", True)), frames[0])
                fingerprint.append(frame.function)

            return fingerprint
        else:
            # Use message for non-exception events
            return [event.message]


# Global instance.
_client: Optional[ErrorTracker] = None


def init(**kwargs) -> ErrorTracker:
    """Initialize the global error tracker client"""
    global _client
    _client = ErrorTracker(**kwargs)
    return _client


def get_client() -> Optional[ErrorTracker]:
    """Get the global error tracker client"""
    return _client


def resolve_client(client: Optional[ErrorTracker] = None) -> ErrorTracker:
    """Return ``client``, else the configured tracker, without reconfiguring it.

    Integrations use this as their default. Calling ``ErrorTracker()`` with no
    arguments would re-run ``__init__`` on the singleton with no DSN and disable
    a tracker the app already configured.
    """
    if client is not None:
        return client
    if _client is not None:
        return _client
    ref = ErrorTracker._instance_ref
    existing = ref() if ref else None
    if existing is not None and hasattr(existing, "_transport"):
        return existing
    return ErrorTracker()


def reset_global() -> None:
    """Reset the global client."""
    global _client
    if _client is not None:
        _client.close()
    _client = None


def capture_exception(*args, **kwargs) -> Optional[str]:
    """Capture an exception using the global client"""
    # If caller didn't pass an exception and there is no active exception,
    # do not raise (tests expect a no-op returning None).
    if not args and not kwargs and sys.exc_info()[0] is None:
        return None
    client = get_client()
    if client:
        try:
            result = client.capture_exception(*args, **kwargs)
        except Exception:
            return None
        return result
    return None


def capture_message(message: str, *args, **kwargs) -> Optional[str]:
    """Capture a message using the global client"""
    client = get_client()
    if client:
        result = client.capture_message(message, *args, **kwargs)
        return result
    return None


def add_breadcrumb(*args, **kwargs) -> None:
    """Add a breadcrumb using the global client"""
    client = get_client()
    if client:
        client.add_breadcrumb(*args, **kwargs)


def set_user(**user_data) -> None:
    """Set user context using the global client"""
    client = get_client()
    if client:
        client.set_user(**user_data)


def set_tag(key: str, value: str) -> None:
    """Set a tag using the global client"""
    client = get_client()
    if client:
        client.set_tag(key, value)


def set_extra(key: str, value: Any) -> None:
    """Set extra context data using the global client"""
    client = get_client()
    if client:
        client.set_extra(key, value)
