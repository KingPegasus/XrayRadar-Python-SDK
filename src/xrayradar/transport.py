"""
Transport layer for sending events to the error tracking server
"""

import copy
import json
import logging
import os
import queue
import threading
import time
from abc import ABC, abstractmethod
from typing import Dict, Any, Optional
from urllib.parse import urlparse

import requests

from .exceptions import TransportError, RateLimitedError, InvalidDsnError
from .version import get_version

DEFAULT_TIMEOUT = 5.0
DEFAULT_QUEUE_SIZE = 100

_logger = logging.getLogger(__name__)


class Transport(ABC):
    """Abstract base class for transport implementations"""

    @abstractmethod
    def send_event(self, event_data: Dict[str, Any]) -> None:
        """Send an event to the server"""
        pass  # pragma: no cover

    @abstractmethod
    def flush(self, timeout: Optional[float] = None) -> None:
        """Flush any pending events"""
        pass  # pragma: no cover


class HttpTransport(Transport):
    """HTTP transport for sending events to a server"""

    def _redact_dsn(self, dsn: str) -> str:
        """Redact secrets from DSN for safe error reporting."""
        try:
            parsed = urlparse(dsn)
            if not parsed.scheme or not parsed.netloc:
                return "<invalid dsn>"

            hostname = parsed.hostname or ""
            port = f":{parsed.port}" if parsed.port else ""
            path = parsed.path or ""

            # Keep username/public key if present, but never include password.
            if parsed.username:
                return f"{parsed.scheme}://{parsed.username}@{hostname}{port}{path}"
            return f"{parsed.scheme}://{hostname}{port}{path}"
        except Exception:
            return "<invalid dsn>"

    def __init__(
        self,
        dsn: str,
        auth_token: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
        verify_ssl: bool = True,
        max_payload_size: int = 100 * 1024,  # 100KB
    ):
        """
        Initialize HTTP transport

        Args:
            dsn: Data Source Name (e.g., "https://public_key@host/project_id")
            auth_token: Token sent as X-Xrayradar-Token (falls back to XRAYRADAR_AUTH_TOKEN)
            timeout: Request timeout in seconds
            verify_ssl: Whether to verify SSL certificates
            max_payload_size: Maximum payload size in bytes
        """
        self.timeout = timeout
        self.verify_ssl = verify_ssl
        self.max_payload_size = max_payload_size

        # Parse DSN
        parsed = self._parse_dsn(dsn)
        self.project_id = parsed["project_id"]
        self.server_url = parsed["server_url"]

        # Create session
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "User-Agent": f"xrayradar/{get_version()}",
        })

        token = (auth_token or "").strip() or os.getenv("XRAYRADAR_AUTH_TOKEN")
        if token:
            self.session.headers["X-Xrayradar-Token"] = token

    def _parse_dsn(self, dsn: str) -> Dict[str, str]:
        """Parse DSN string into components"""
        try:
            # Supported formats:
            # - {PROTOCOL}://{HOST}:{PORT}/{PROJECT_ID}
            parsed = urlparse(dsn)

            if not parsed.scheme or not parsed.netloc:
                raise InvalidDsnError(
                    f"Invalid DSN format: {self._redact_dsn(dsn)}. "
                    f"Expected format: https://xrayradar.com/your_project_id. "
                    f"Please check your DSN in your XrayRadar project settings.")

            # Extract project ID from path
            path_parts = parsed.path.strip("/").split("/")
            if not path_parts:
                raise InvalidDsnError(
                    f"Missing project ID in DSN: {self._redact_dsn(dsn)}. "
                    f"The DSN must include a project ID in the path, e.g., "
                    f"https://xrayradar.com/your_project_id")

            project_id = path_parts[-1]
            if not project_id:
                raise InvalidDsnError(
                    f"Missing project ID in DSN: {self._redact_dsn(dsn)}. "
                    f"The project ID cannot be empty. Please verify your DSN "
                    f"in your XrayRadar project settings.")

            # Build server URL
            server_url = f"{parsed.scheme}://{parsed.hostname}"
            if parsed.port:
                server_url += f":{parsed.port}"

            return {
                "project_id": project_id,
                "server_url": server_url,
            }

        except Exception as e:
            if isinstance(e, InvalidDsnError):
                raise
            raise InvalidDsnError(
                f"Failed to parse DSN: {self._redact_dsn(dsn)}. "
                f"Error: {str(e)}. Please verify your DSN format is correct: "
                f"https://xrayradar.com/your_project_id") from e

    def send_event(self, event_data: Dict[str, Any]) -> None:
        """Send an event to the server"""
        try:
            # Check payload size
            payload = json.dumps(event_data)
            if len(payload.encode('utf-8')) > self.max_payload_size:
                # Truncate large payloads
                event_data = self._truncate_payload(event_data)
                payload = json.dumps(event_data)

            url = f"{self.server_url}/api/{self.project_id}/store/"

            response = self.session.post(
                url,
                data=payload,
                timeout=self.timeout,
                verify=self.verify_ssl,
            )

            # Handle response
            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After", "60")
                raise RateLimitedError(
                    f"Rate limited by XrayRadar server. Please wait {retry_after} seconds "
                    f"before sending more events. Consider reducing your event volume or "
                    f"adjusting the sample_rate configuration.")

            elif response.status_code >= 400:
                body = (response.text or "").strip()
                if body:
                    body = body[:200]
                    error_msg = f"HTTP {response.status_code}: {body}"
                else:
                    error_msg = f"HTTP {response.status_code}"
                
                # Provide helpful context based on status code
                if response.status_code == 401:
                    error_msg += ". Authentication failed. Please verify your XRAYRADAR_AUTH_TOKEN is correct."
                elif response.status_code == 403:
                    error_msg += ". Access forbidden. Please check your project permissions and authentication token."
                elif response.status_code == 404:
                    error_msg += ". Project not found. Please verify your DSN and project ID are correct."
                elif response.status_code >= 500:
                    error_msg += ". Server error. Please try again later or contact XrayRadar support."
                
                raise TransportError(f"Failed to send event to XrayRadar: {error_msg}")

        except requests.exceptions.RequestException as e:
            raise TransportError(
                f"Network error while sending event to XrayRadar: {e}. "
                f"Please check your network connection and XrayRadar server availability.") from e
        except (ValueError, TypeError) as e:
            raise TransportError(
                f"Failed to encode event data: {e}. "
                f"This may indicate invalid data in the event payload. "
                f"Please check your event data and try again.") from e

    def _truncate_payload(self, event_data: Dict[str, Any]) -> Dict[str, Any]:
        """Truncate large payloads to fit within size limits"""
        # Create a copy to avoid modifying the original
        truncated = event_data.copy()

        # Truncate large fields
        if "message" in truncated and len(truncated["message"]) > 1000:
            truncated["message"] = truncated["message"][:1000] + \
                "... (truncated)"

        # Truncate exception stack traces
        if "exception" in truncated and "values" in truncated["exception"]:
            for exc_value in truncated["exception"]["values"]:
                if "stacktrace" in exc_value and "frames" in exc_value["stacktrace"]:
                    frames = exc_value["stacktrace"]["frames"]
                    # Keep only the first 50 frames
                    if len(frames) > 50:
                        exc_value["stacktrace"]["frames"] = frames[:50]

        # Truncate breadcrumbs
        if "breadcrumbs" in truncated and len(truncated["breadcrumbs"]) > 100:
            truncated["breadcrumbs"] = truncated["breadcrumbs"][:100]

        return truncated

    def flush(self, timeout: Optional[float] = None) -> None:
        """No-op: HttpTransport sends synchronously. Wrap it in BackgroundTransport
        to send off the calling thread."""
        pass

    def close(self) -> None:
        """Close the underlying HTTP session"""
        try:
            self.session.close()
        except Exception as e:  # pragma: no cover
            _logger.debug("xrayradar: error closing HTTP session: %s", e)


_STOP = object()


def _should_log(count: int) -> bool:
    """Log the 1st, 10th, 100th, ... occurrence to avoid flooding logs."""
    while count >= 10 and count % 10 == 0:
        count //= 10
    return count == 1


class BackgroundTransport(Transport):
    """Sends events from a daemon worker thread so callers never block on I/O.

    Events are put on a bounded queue. When the queue is full, new events are
    dropped and counted in ``dropped_events``. ``flush(timeout)`` waits until the
    queue has drained (or the timeout expires).
    """

    def __init__(self, transport: Transport, queue_size: int = DEFAULT_QUEUE_SIZE):
        if queue_size <= 0:
            raise ValueError(f"queue_size must be positive, got {queue_size}")
        self.transport = transport
        self.queue_size = queue_size
        self.dropped_events = 0
        self._failed_sends = 0
        self._counter_lock = threading.Lock()
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=queue_size)
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._pid: Optional[int] = None
        self._closed = False

    def _ensure_worker(self) -> bool:
        """Start the worker thread if needed. Returns False if it can't be started."""
        pid = os.getpid()
        thread = self._thread
        if thread is not None and thread.is_alive() and self._pid == pid:
            return True
        with self._lock:
            thread = self._thread
            if thread is not None and thread.is_alive() and self._pid == pid:
                return True
            if self._pid is not None and self._pid != pid:
                # Forked: the parent's queue (and its locks) can't be trusted.
                self._queue = queue.Queue(maxsize=self.queue_size)
            thread = threading.Thread(
                target=self._worker, args=(self._queue,),
                name="xrayradar-transport", daemon=True)
            try:
                thread.start()
            except RuntimeError:
                # e.g. interpreter shutdown: new threads can't be started.
                return False
            self._thread = thread
            self._pid = pid
            return True

    def _worker(self, q: "queue.Queue[Any]") -> None:
        while True:
            item = q.get()
            try:
                if item is _STOP:
                    return
                self.transport.send_event(item)
            except Exception as e:
                with self._counter_lock:
                    self._failed_sends += 1
                    failed = self._failed_sends
                if _should_log(failed):
                    _logger.warning(
                        "xrayradar: failed to send event (%d failures so far): %s", failed, e)
            finally:
                q.task_done()

    def send_event(self, event_data: Dict[str, Any]) -> None:
        """Queue an event for sending. Never blocks."""
        if self._closed:
            return
        # Snapshot now: the worker serializes later, and the caller may still
        # mutate objects referenced by the event (e.g. breadcrumb data dicts).
        try:
            event_data = copy.deepcopy(event_data)
        except Exception as e:  # uncopyable values: send the live data rather than nothing
            _logger.debug("xrayradar: could not snapshot event: %s", e)
        if not self._ensure_worker():
            # No worker available (interpreter shutting down): best effort, inline.
            self.transport.send_event(event_data)
            return
        try:
            self._queue.put_nowait(event_data)
        except queue.Full:
            with self._counter_lock:
                self.dropped_events += 1
                dropped = self.dropped_events
            if _should_log(dropped):
                _logger.warning(
                    "xrayradar: event queue full (%d), dropping event (%d dropped so far)",
                    self.queue_size, dropped)

    def flush(self, timeout: Optional[float] = None) -> bool:
        """Wait for queued events to be sent.

        Args:
            timeout: Maximum seconds to wait; None waits until the queue drains.

        Returns:
            True if the queue drained, False if the timeout expired first.
        """
        if self._pid is not None and self._pid != os.getpid():
            return True  # the queue belongs to the parent process
        q = self._queue
        deadline = None if timeout is None else time.monotonic() + timeout
        with q.all_tasks_done:
            while q.unfinished_tasks:
                if deadline is None:
                    q.all_tasks_done.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    q.all_tasks_done.wait(remaining)
        # Then let the wrapped transport flush anything it buffers itself.
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        inner = self.transport.flush(remaining)
        return inner is not False

    def close(self, timeout: Optional[float] = 2.0) -> None:
        """Flush (up to ``timeout`` seconds), stop the worker and close the inner transport."""
        if self._closed:
            return
        deadline = None if timeout is None else time.monotonic() + timeout
        self.flush(timeout)
        self._closed = True
        thread = self._thread
        if thread is not None and thread.is_alive() and self._pid == os.getpid():
            try:
                self._queue.put_nowait(_STOP)
            except queue.Full:
                pass  # daemon thread; it dies with the process
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            thread.join(remaining)
            if thread.is_alive():
                # Still sending: don't close the session under it (requests
                # sessions aren't thread-safe). The daemon thread ends with the process.
                return
        inner_close = getattr(self.transport, "close", None)
        if callable(inner_close):
            try:
                inner_close()
            except Exception as e:  # pragma: no cover
                _logger.debug("xrayradar: error closing transport: %s", e)


class DebugTransport(Transport):
    """Debug transport that prints events to console"""

    def send_event(self, event_data: Dict[str, Any]) -> None:
        """Print event to console for debugging"""
        print(
            f"[ErrorTracker] Event: {json.dumps(event_data, indent=2, default=str)}")

    def flush(self, timeout: Optional[float] = None) -> None:
        """No-op for debug transport"""
        pass


class NullTransport(Transport):
    """Null transport that discards all events"""

    def send_event(self, event_data: Dict[str, Any]) -> None:
        """Discard event"""
        pass

    def flush(self, timeout: Optional[float] = None) -> None:
        """No-op for null transport"""
        pass
