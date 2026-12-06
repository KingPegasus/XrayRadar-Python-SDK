"""Regression tests for issues found in code review of the 1.0.0 changes."""

import logging
import threading
import time
from types import SimpleNamespace

import pytest

import xrayradar.client as client_mod
from xrayradar.client import ErrorTracker, resolve_client
from xrayradar.integrations.fastapi import FastAPIIntegration, _request_info
from xrayradar.integrations.logging import LoggingHandler
from xrayradar.scrubbing import scrub_text
from xrayradar.transport import BackgroundTransport, Transport, _should_log


class RecordingTransport(Transport):
    def __init__(self):
        self.events = []

    def send_event(self, event_data):
        self.events.append(event_data)

    def flush(self, timeout=None):
        pass


@pytest.fixture
def tracker():
    transport = RecordingTransport()
    t = ErrorTracker(transport=transport)
    t.recorded = transport.events
    yield t
    client_mod._client = None


# -- logging feedback loop ---------------------------------------------------------


def test_logging_handler_ignores_sdk_loggers(tracker):
    handler = LoggingHandler(client=tracker, level=logging.WARNING)
    for name in ("xrayradar", "xrayradar.transport", "xrayradar.client"):
        handler.emit(logging.LogRecord(name, logging.WARNING, __file__, 1, "x", None, None))
    assert tracker.recorded == []

    handler.emit(logging.LogRecord("xrayradarish", logging.WARNING, __file__, 1, "x", None, None))
    assert len(tracker.recorded) == 1


def test_logging_handler_does_not_recurse(tracker):
    handler = LoggingHandler(client=tracker, level=logging.WARNING)
    app_logger = logging.getLogger("review.app")
    app_logger.addHandler(handler)
    app_logger.propagate = False

    def before_send(event):
        # Logging while capturing (like a transport warning would) must not loop.
        app_logger.warning("nested warning")
        return event

    tracker.before_send = before_send
    try:
        app_logger.warning("outer")
    finally:
        app_logger.removeHandler(handler)
        app_logger.propagate = True

    assert [e["message"] for e in tracker.recorded] == ["outer"]


def test_queue_full_warning_is_rate_limited(caplog):
    gate = threading.Event()

    class Blocked(Transport):
        def send_event(self, event_data):
            gate.wait(5)

        def flush(self, timeout=None):
            pass

    bg = BackgroundTransport(Blocked(), queue_size=1)
    with caplog.at_level(logging.WARNING, logger="xrayradar.transport"):
        for i in range(60):
            bg.send_event({"n": i})
    warnings = [r for r in caplog.records if "queue full" in r.getMessage()]
    assert 1 <= len(warnings) <= 3  # 1st and 10th drop (maybe not 100th)
    gate.set()
    bg.close()


def test_should_log_powers_of_ten():
    assert [n for n in range(1, 1001) if _should_log(n)] == [1, 10, 100, 1000]


# -- fingerprint scrubbing -------------------------------------------------------------


def test_fingerprint_is_scrubbed_without_pii(tracker):
    tracker.capture_message("insert failed: Key (email)=(alice@example.com) already exists.")
    event = tracker.recorded[-1]
    assert "alice@example.com" not in str(event)
    assert event["fingerprint"] == [
        "insert failed: Key (email)=([Filtered]) already exists."]


def test_fingerprint_kept_with_pii():
    transport = RecordingTransport()
    t = ErrorTracker(transport=transport, send_default_pii=True)
    t.capture_message("Key (email)=(alice@example.com) already exists.")
    assert "alice@example.com" in transport.events[0]["fingerprint"][0]


# -- scrubber: expression indexes -------------------------------------------------------


@pytest.mark.parametrize("detail", [
    "DETAIL:  Key (lower(email::text))=(alice@example.com) already exists.",
    "DETAIL:  Key (lower(email::text), tenant_id)=(alice@example.com, 7) already exists.",
    "DETAIL:  Key (email)=(alice@example.com) already exists.",
])
def test_scrubber_handles_expression_index_keys(detail):
    scrubbed = scrub_text(detail)
    assert "alice@example.com" not in scrubbed
    assert "=([Filtered]) already exists." in scrubbed


# -- snapshot before queueing -----------------------------------------------------------


def test_background_transport_snapshots_events():
    gate = threading.Event()
    sent = []

    class Gated(Transport):
        def send_event(self, event_data):
            gate.wait(5)
            sent.append(event_data)

        def flush(self, timeout=None):
            pass

    bg = BackgroundTransport(Gated())
    data = {"items": [1]}
    bg.send_event({"breadcrumbs": [{"data": data}]})
    data["items"].append(2)  # caller mutates after capture
    gate.set()
    assert bg.flush(timeout=5)
    assert sent[0]["breadcrumbs"][0]["data"] == {"items": [1]}
    bg.close()


def test_background_transport_sends_uncopyable_event_anyway():
    sent = []

    class Rec(Transport):
        def send_event(self, event_data):
            sent.append(event_data)

        def flush(self, timeout=None):
            pass

    bg = BackgroundTransport(Rec())
    lock = threading.Lock()
    bg.send_event({"extra": {"lock": lock}})
    assert bg.flush(timeout=5)
    assert sent[0]["extra"]["lock"] is lock
    bg.close()


# -- resolve_client: no reconfiguring the singleton --------------------------------------


def test_resolve_client_prefers_explicit_then_global_then_singleton(tracker):
    other = object()
    assert resolve_client(other) is other  # type: ignore[arg-type]

    configured = client_mod.init(transport=RecordingTransport())
    assert resolve_client() is configured
    assert configured.is_enabled()

    client_mod._client = None
    assert resolve_client() is configured  # live singleton, not re-initialised
    assert configured.is_enabled()


def test_fastapi_integration_without_client_keeps_configured_tracker(monkeypatch):
    import xrayradar.integrations.fastapi as fastapi_mod

    monkeypatch.setattr(fastapi_mod, "FastAPI", object)
    transport = RecordingTransport()
    configured = client_mod.init(transport=transport)
    app = SimpleNamespace(middlewares=[])
    app.add_middleware = lambda cls, **kw: app.middlewares.append(kw)
    try:
        integration = FastAPIIntegration(app)
        assert integration.client is configured
        assert configured.is_enabled()
        assert configured._transport is transport
        assert app.middlewares[0]["client"] is configured
    finally:
        client_mod._client = None


# -- atexit + close timing ---------------------------------------------------------------


def test_atexit_registered_once(monkeypatch):
    calls = []
    monkeypatch.setattr(client_mod, "_atexit_registered", False)
    monkeypatch.setattr(client_mod.atexit, "register", lambda fn, *a: calls.append(fn))
    ErrorTracker(transport=RecordingTransport())
    ErrorTracker(transport=RecordingTransport())
    ErrorTracker(debug=True)
    assert calls == [client_mod._close_at_exit]


def test_close_at_exit_closes_live_tracker(monkeypatch):
    t = ErrorTracker(transport=RecordingTransport())
    closed = []
    monkeypatch.setattr(t, "close", lambda *a, **k: closed.append(True))
    client_mod._close_at_exit()
    assert closed == [True]


def test_close_waits_at_most_timeout_total():
    gate = threading.Event()
    inner_closed = []

    class Stuck(Transport):
        def send_event(self, event_data):
            gate.wait(10)

        def flush(self, timeout=None):
            pass

        def close(self):
            inner_closed.append(True)

    bg = BackgroundTransport(Stuck())
    t = ErrorTracker(transport=bg)
    bg.send_event({"n": 1})
    start = time.monotonic()
    t.close(timeout=0.3)
    assert time.monotonic() - start < 1.0
    # Worker still busy: the inner transport (HTTP session) is left open.
    assert inner_closed == []
    gate.set()


def test_background_flush_flushes_wrapped_transport():
    flushed = []

    class Buffering(Transport):
        def send_event(self, event_data):
            pass

        def flush(self, timeout=None):
            flushed.append(timeout)
            return False  # still has buffered events

    bg = BackgroundTransport(Buffering())
    bg.send_event({"n": 1})
    assert bg.flush(timeout=5) is False
    assert flushed and flushed[-1] is not None and flushed[-1] <= 5
    bg.close(timeout=1)


# -- scopes -----------------------------------------------------------------------------


def test_nested_new_scope_inherits_and_discards(tracker):
    with tracker.new_scope(isolated=True):
        tracker.set_user(id="u1")
        tracker.set_context("request", {"url": "http://x/r"})
        tracker.add_breadcrumb("outer")
        with tracker.new_scope():
            tracker.set_tag("job", "x")
            tracker.add_breadcrumb("inner")
            tracker.capture_message("inside")
        tracker.capture_message("after")
        with tracker.new_scope(isolated=True):
            tracker.capture_message("isolated")

    inside, after, isolated = tracker.recorded
    assert inside["contexts"]["user"]["id"] == "u1"
    assert inside["contexts"]["request"]["url"] == "http://x/r"
    assert inside["contexts"]["tags"]["job"] == "x"
    assert [b["message"] for b in inside["breadcrumbs"]] == ["outer", "inner"]

    assert "job" not in after["contexts"]["tags"]
    assert [b["message"] for b in after["breadcrumbs"]] == ["outer"]

    assert isolated["contexts"]["user"] is None
    assert isolated["breadcrumbs"] == []


def test_pop_scope_twice_does_not_raise(tracker):
    token = tracker.push_scope()
    tracker.pop_scope(token)
    tracker.pop_scope(token)  # reused token -> RuntimeError handled
    assert tracker.get_scope() is None


def test_none_tag_values_are_skipped(tracker):
    tracker.capture_message("x", tags={"tier": None, "region": "eu"})
    assert tracker.recorded[-1]["contexts"]["tags"] == {"region": "eu"}


# -- Django middleware records request and user ------------------------------------------


def test_django_middleware_records_request_and_user(tracker, monkeypatch):
    import xrayradar.integrations.django as django_mod

    monkeypatch.setattr(django_mod, "get_client", lambda: tracker)

    class User:
        is_authenticated = True
        id = 5
        username = "bob"
        email = "bob@example.com"

    class Req:
        method = "GET"
        path = "/orders"
        META = {"QUERY_STRING": "page=2", "REMOTE_ADDR": "203.0.113.9", "SERVER_PORT": "443"}
        headers = {"User-Agent": "pytest", "Authorization": "secret"}

        def build_absolute_uri(self):
            return "https://shop.test/orders?page=2"

        def get_host(self):
            return "shop.test"

    request = Req()

    def view(req):
        req.user = User()  # set later by AuthenticationMiddleware
        mw.process_exception(req, ValueError("boom"))
        return "response"

    mw = django_mod.ErrorTrackerMiddleware(view)
    assert mw(request) == "response"

    event = tracker.recorded[-1]
    ctx = event["contexts"]
    assert ctx["request"]["url"] == "https://shop.test/orders"
    assert "Authorization" not in ctx["request"]["headers"]
    assert ctx["user"]["id"] == "5"
    assert event["breadcrumbs"][0]["message"] == "GET /orders"
    assert tracker.get_scope() is None
    assert tracker._context.user is None


# -- FastAPI request info -----------------------------------------------------------------


def test_request_info_ipv6_host_and_root_path_prefix():
    info = _request_info({
        "type": "http", "scheme": "http", "path": "/apiary", "root_path": "/api",
        "headers": [(b"host", b"[::1]:8000")], "server": ("::1", 8000),
    })
    assert info["env"]["SERVER_NAME"] == "::1"
    assert info["url"] == "http://[::1]:8000/api/apiary"

    info = _request_info({"type": "http", "path": "/api/x", "root_path": "/api",
                          "headers": [(b"host", b"h")]})
    assert info["url"] == "http://h/api/x"
    info = _request_info({"type": "http", "path": "/api", "root_path": "/api",
                          "headers": [(b"host", b"h")]})
    assert info["url"] == "http://h/api"
