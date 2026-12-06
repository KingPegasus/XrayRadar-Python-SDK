"""Context isolation, level coercion, sampling, fingerprinting and scrubbing."""

import asyncio
import threading
from unittest.mock import patch

import pytest

from xrayradar.client import ErrorTracker, _coerce_level
from xrayradar.models import Level, StackFrame, _is_in_app
from xrayradar.scrubbing import scrub_text
from xrayradar.transport import Transport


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
    return t


# -- issue 3: string levels ------------------------------------------------------


def test_capture_message_accepts_string_level(tracker):
    assert tracker.capture_message("careful", level="warning") is not None
    assert tracker.recorded[-1]["level"] == "warning"


def test_capture_exception_accepts_string_level(tracker):
    tracker.capture_exception(ValueError("x"), level="FATAL")
    assert tracker.recorded[-1]["level"] == "fatal"


def test_unknown_string_level_falls_back_to_error(tracker, caplog):
    tracker.capture_message("x", level="loud")
    assert tracker.recorded[-1]["level"] == "error"
    assert "unknown level" in caplog.text


def test_breadcrumb_string_level(tracker):
    tracker.add_breadcrumb("b", level="info")
    tracker.capture_message("x")
    assert tracker.recorded[-1]["breadcrumbs"][0]["level"] == "info"


def test_coerce_level():
    assert _coerce_level(Level.INFO) is Level.INFO
    assert _coerce_level("Debug") is Level.DEBUG
    assert _coerce_level(None) is Level.ERROR


# -- issue 4: per-event context copies ------------------------------------------------


def test_extra_kwargs_do_not_leak_into_later_events(tracker):
    tracker.capture_exception(ValueError("a"), request={"url": "http://x/a"}, job="1")
    tracker.capture_message("second")

    first, second = tracker.recorded
    assert first["contexts"]["extra"]["job"] == "1"
    assert "request" in first["contexts"]["extra"]
    assert second["contexts"]["extra"] == {}
    assert tracker._context.extra == {}


def test_tags_kwarg_becomes_event_tags(tracker):
    tracker.set_tag("global", "1")
    tracker.capture_message("x", tags={"framework": "fastapi"})
    tags = tracker.recorded[-1]["contexts"]["tags"]
    assert tags == {"global": "1", "framework": "fastapi"}
    assert tracker._context.tags == {"global": "1"}


def test_before_send_mutations_do_not_change_global_state():
    transport = RecordingTransport()

    def before_send(event):
        event.contexts.tags["mutated"] = "yes"
        event.contexts.extra["mutated"] = "yes"
        event.contexts.user.id = "changed"
        return event

    t = ErrorTracker(transport=transport, before_send=before_send)
    t.set_user(id="original")
    t.capture_message("x")

    assert transport.events[0]["contexts"]["tags"]["mutated"] == "yes"
    assert t._context.tags == {}
    assert t._context.extra == {}
    assert t._context.user.id == "original"


def test_uncopyable_extra_values_are_tolerated(tracker):
    lock = threading.Lock()  # can't be deep-copied
    tracker.set_extra("lock", lock)
    tracker.capture_message("x", other=lock)
    assert len(tracker.recorded) == 1


# -- issue 4: scopes ---------------------------------------------------------------


def test_new_scope_isolates_and_restores(tracker):
    tracker.set_tag("global", "1")
    tracker.add_breadcrumb("global crumb")

    with tracker.new_scope() as scope:
        assert tracker.get_scope() is scope
        tracker.set_user(id="u1")
        tracker.set_tag("scoped", "1")
        tracker.set_extra("k", "v")
        tracker.set_context("request", {"url": "http://x/1", "method": "GET"})
        tracker.set_context("job", {"id": 7})
        tracker.add_breadcrumb("scoped crumb")
        tracker.capture_message("inside")
        tracker.clear_breadcrumbs()
        assert scope.get_breadcrumbs() == []

    assert tracker.get_scope() is None
    tracker.capture_message("outside")

    inside, outside = tracker.recorded
    assert inside["contexts"]["user"]["id"] == "u1"
    assert inside["contexts"]["tags"] == {"global": "1", "scoped": "1"}
    assert inside["contexts"]["extra"] == {"k": "v", "job": {"id": 7}}
    assert inside["contexts"]["request"]["url"] == "http://x/1"
    assert [b["message"] for b in inside["breadcrumbs"]] == ["scoped crumb"]

    assert outside["contexts"]["user"] is None
    assert outside["contexts"]["tags"] == {"global": "1"}
    assert outside["contexts"]["request"] is None
    assert [b["message"] for b in outside["breadcrumbs"]] == ["global crumb"]


def test_set_context_user_inside_scope(tracker):
    with tracker.new_scope():
        tracker.set_context("user", {"id": "scoped"})
        tracker.capture_message("x")
    assert tracker.recorded[-1]["contexts"]["user"]["id"] == "scoped"
    assert tracker._context.user is None


def test_scope_breadcrumbs_respect_max():
    transport = RecordingTransport()
    t = ErrorTracker(transport=transport, max_breadcrumbs=2)
    with t.new_scope():
        for i in range(5):
            t.add_breadcrumb(str(i))
        t.capture_message("x")
    assert [b["message"] for b in transport.events[0]["breadcrumbs"]] == ["3", "4"]


def test_threads_get_isolated_scopes(tracker):
    barrier = threading.Barrier(2)

    def worker(name):
        with tracker.new_scope():
            tracker.set_user(id=name)
            tracker.add_breadcrumb(name)
            barrier.wait()
            tracker.capture_message(name)

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b")]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    for event in tracker.recorded:
        assert event["contexts"]["user"]["id"] == event["message"]
        assert [b["message"] for b in event["breadcrumbs"]] == [event["message"]]


def test_asyncio_tasks_get_isolated_scopes(tracker):
    async def handle(name):
        with tracker.new_scope():
            tracker.set_user(id=name)
            await asyncio.sleep(0.01)
            tracker.capture_message(name)

    async def main():
        await asyncio.gather(handle("a"), handle("b"))

    asyncio.run(main())
    for event in tracker.recorded:
        assert event["contexts"]["user"]["id"] == event["message"]


def test_pop_scope_with_foreign_token_clears_scope(tracker):
    import contextvars

    ctx = contextvars.copy_context()
    token = ctx.run(tracker.push_scope)
    tracker.push_scope()
    tracker.pop_scope(token)  # token belongs to another context
    assert tracker.get_scope() is None


# -- issue 6: PII ---------------------------------------------------------------


def test_request_body_dropped_without_pii(tracker):
    with tracker.new_scope():
        tracker.set_context("request", {"url": "http://x/?a=1", "data": "password=hunter2"})
        tracker.capture_message("x", request={"url": "http://x", "data": "secret"})
    ctx = tracker.recorded[-1]["contexts"]
    assert ctx["request"]["data"] is None
    assert "data" not in ctx["extra"]["request"]


def test_request_body_kept_with_pii():
    transport = RecordingTransport()
    t = ErrorTracker(transport=transport, send_default_pii=True)
    with t.new_scope():
        t.set_context("request", {"url": "http://x/", "data": "body"})
        t.capture_message("x")
    assert transport.events[0]["contexts"]["request"]["data"] == "body"


POSTGRES_UNIQUE = (
    'duplicate key value violates unique constraint "users_email_key"\n'
    "DETAIL:  Key (email)=(alice@example.com) already exists."
)
POSTGRES_NOT_NULL = (
    'null value in column "name" violates not-null constraint\n'
    "DETAIL:  Failing row contains (1, null, alice@example.com)."
)
SQLALCHEMY = (
    "(psycopg2.errors.UniqueViolation) duplicate key\n"
    "[SQL: INSERT INTO users (email, pw) VALUES (%(email)s, %(pw)s)]\n"
    "[parameters: {'email': 'alice@example.com', 'pw': 'x]y'}]\n"
    "(Background on this error at: https://sqlalche.me/e/20/gkpj)"
)


@pytest.mark.parametrize("text", [POSTGRES_UNIQUE, POSTGRES_NOT_NULL, SQLALCHEMY])
def test_scrub_text_removes_row_values(text):
    scrubbed = scrub_text(text)
    assert "alice@example.com" not in scrubbed
    assert "[Filtered]" in scrubbed


def test_scrub_text_keeps_structure():
    assert scrub_text(POSTGRES_UNIQUE).endswith("Key (email)=([Filtered]) already exists.")
    assert "[SQL: INSERT INTO users" in scrub_text(SQLALCHEMY)
    assert "(Background on this error" in scrub_text(SQLALCHEMY)
    assert scrub_text("") == ""
    assert scrub_text("plain error") == "plain error"


def test_exception_values_scrubbed_without_pii(tracker):
    tracker.capture_exception(RuntimeError(POSTGRES_UNIQUE))
    event = tracker.recorded[-1]
    assert "alice@example.com" not in event["message"]
    assert "alice@example.com" not in event["exception"]["values"][0]["value"]


def test_exception_values_not_scrubbed_with_pii():
    transport = RecordingTransport()
    t = ErrorTracker(transport=transport, send_default_pii=True)
    t.capture_exception(RuntimeError(POSTGRES_UNIQUE))
    assert "alice@example.com" in transport.events[0]["exception"]["values"][0]["value"]


# -- issue 6: sampling and fingerprint -------------------------------------------------


def test_sampling_uses_module_random():
    t = ErrorTracker(transport=RecordingTransport(), sample_rate=0.5)
    with patch("xrayradar.client.random.random", return_value=0.4):
        assert t._should_sample() is True
    with patch("xrayradar.client.random.random", return_value=0.6):
        assert t._should_sample() is False
    t.sample_rate = 1.0
    with patch("xrayradar.client.random.random", side_effect=AssertionError):
        assert t._should_sample() is True


def test_fingerprint_uses_innermost_in_app_frame(tracker):
    from xrayradar.models import Event, ExceptionInfo

    event = Event.from_exception(ValueError("x"))
    event.exception = ExceptionInfo(type="ValueError", value="x", stacktrace=[
        StackFrame("/venv/lib/site-packages/lib/core.py", "lib_inner", 1, in_app=False),
        StackFrame("/app/service.py", "create_user", 2, in_app=True),
        StackFrame("/app/main.py", "handler", 3, in_app=True),
    ])
    assert tracker._generate_fingerprint(event) == ["ValueError", "create_user"]

    event.exception.stacktrace = [
        StackFrame("/venv/lib/site-packages/a.py", "only_lib", 1, in_app=False)]
    assert tracker._generate_fingerprint(event) == ["ValueError", "only_lib"]


def test_real_exception_frames_are_innermost_first(tracker):
    def inner():
        raise ValueError("deep")

    def outer():
        inner()

    try:
        outer()
    except ValueError as e:
        tracker.capture_exception(e)

    frames = tracker.recorded[-1]["exception"]["values"][0]["stacktrace"]["frames"]
    assert frames[0]["function"] == "inner"
    assert tracker.recorded[-1]["fingerprint"][-1] == "inner"


@pytest.mark.parametrize("path,expected", [
    ("/app/src/main.py", True),
    ("/home/u/.venv/lib/python3.12/site-packages/requests/api.py", False),
    ("C:\\proj\\.venv\\Lib\\site-packages\\starlette\\routing.py", False),
    ("/usr/lib/python3/dist-packages/x.py", False),
    ("/usr/lib/python3.12/asyncio/base_events.py", False),
    ("<frozen runpy>", False),
])
def test_is_in_app(path, expected):
    assert _is_in_app(path) is expected


def test_stdlib_frames_not_in_app():
    import json
    assert _is_in_app(json.__file__) is False


# -- breadcrumbs must not leak query strings without PII -------------------------


def test_breadcrumb_urls_and_query_strings_stripped_without_pii(tracker):
    tracker.add_breadcrumb(
        "GET /reset-password",
        category="http",
        data={
            "url": "http://x/reset-password?token=secret&email=alice@example.com#frag",
            "query_string": "token=secret&email=alice@example.com",
            "path": "/reset-password",
        },
    )
    tracker.add_breadcrumb("db error", data={"note": POSTGRES_UNIQUE})
    tracker.add_breadcrumb(f"failed: {POSTGRES_UNIQUE}")
    tracker.capture_message("x")

    crumbs = tracker.recorded[-1]["breadcrumbs"]
    assert crumbs[0]["data"] == {
        "url": "http://x/reset-password", "query_string": None, "path": "/reset-password"}
    assert "alice@example.com" not in crumbs[2]["message"]
    assert "token=secret" not in str(tracker.recorded[-1])
    # The stored breadcrumb itself is untouched; only the outgoing copy is cleaned.
    assert "token=secret" in tracker._breadcrumbs[0].data["url"]


def test_breadcrumb_query_strings_kept_with_pii():
    transport = RecordingTransport()
    t = ErrorTracker(transport=transport, send_default_pii=True)
    t.add_breadcrumb("GET /", data={"url": "http://x/?a=1", "query_string": "a=1"})
    t.capture_message("x")
    assert transport.events[0]["breadcrumbs"][0]["data"] == {
        "url": "http://x/?a=1", "query_string": "a=1"}


# -- header filtering ------------------------------------------------------------

PROXY_HEADERS = {
    "X-Forwarded-For": "203.0.113.7, 10.0.0.1",
    "X-Real-IP": "203.0.113.7",
    "Forwarded": "for=203.0.113.7",
    "CF-Connecting-IP": "203.0.113.7",
    "True-Client-IP": "203.0.113.7",
    "Proxy-Authorization": "Basic abc",
    "X-Auth-Token": "tok",
    "X-CSRFToken": "csrf",
    "User-Agent": "pytest",
}


def test_filter_headers_credentials_always_ip_optional():
    from xrayradar.scrubbing import filter_headers

    kept = filter_headers(PROXY_HEADERS)
    assert "Proxy-Authorization" not in kept
    assert "X-Auth-Token" not in kept
    assert "X-CSRFToken" not in kept
    assert kept["X-Forwarded-For"] == "203.0.113.7, 10.0.0.1"

    assert filter_headers(PROXY_HEADERS, drop_ip=True) == {"User-Agent": "pytest"}


def test_ip_headers_dropped_without_pii(tracker):
    with tracker.new_scope():
        tracker.set_context("request", {"url": "http://x/", "headers": dict(PROXY_HEADERS)})
        tracker.capture_message("x", request={"url": "http://x/", "headers": dict(PROXY_HEADERS)})
    ctx = tracker.recorded[-1]["contexts"]
    assert ctx["request"]["headers"] == {"User-Agent": "pytest"}
    assert ctx["extra"]["request"]["headers"] == {"User-Agent": "pytest"}
    assert "203.0.113.7" not in str(tracker.recorded[-1])


def test_ip_headers_kept_with_pii():
    transport = RecordingTransport()
    t = ErrorTracker(transport=transport, send_default_pii=True)
    with t.new_scope():
        t.set_context("request", {"url": "http://x/", "headers": {"X-Forwarded-For": "203.0.113.7"}})
        t.capture_message("x")
    assert transport.events[0]["contexts"]["request"]["headers"] == {"X-Forwarded-For": "203.0.113.7"}
