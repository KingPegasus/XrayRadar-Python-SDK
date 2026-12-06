import asyncio

import pytest

from xrayradar.client import ErrorTracker
from xrayradar.integrations import fastapi as fastapi_integration
from xrayradar.integrations.fastapi import (
    ErrorTrackerMiddleware,
    FastAPIIntegration,
    XrayRadarMiddleware,
    _request_info,
)
from xrayradar.transport import Transport


class RecordingTransport(Transport):
    def __init__(self):
        self.events = []

    def send_event(self, event_data):
        self.events.append(event_data)

    def flush(self, timeout=None):
        pass


def make_tracker(**kwargs):
    transport = RecordingTransport()
    tracker = ErrorTracker(transport=transport, **kwargs)
    return tracker, transport


def http_scope(path="/", method="GET", query=b"", headers=None):
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": query,
        "headers": headers if headers is not None else [
            (b"host", b"testserver"),
            (b"user-agent", b"pytest"),
            (b"authorization", b"Bearer secret"),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }


async def call_asgi(app, scope):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    return sent


def status_of(messages):
    return next(m["status"] for m in messages if m["type"] == "http.response.start")


# -- pure ASGI tests (no FastAPI needed) --------------------------------------


def make_app(status=200, exc=None, on_call=None):
    async def app(scope, receive, send):
        if on_call:
            await on_call(scope)
        if exc is not None:
            raise exc
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    return app


def test_middleware_captures_and_reraises_unhandled_exception():
    tracker, transport = make_tracker()
    mw = XrayRadarMiddleware(make_app(exc=RuntimeError("boom")), client=tracker)

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(call_asgi(mw, http_scope("/error", query=b"a=1")))

    assert len(transport.events) == 1
    event = transport.events[0]
    assert event["exception"]["values"][0]["type"] == "RuntimeError"
    assert event["contexts"]["tags"]["framework"] == "fastapi"
    request = event["contexts"]["request"]
    assert request["url"] == "http://testserver/error"  # query stripped without PII
    assert request["method"] == "GET"
    assert "authorization" not in request["headers"]
    assert event["breadcrumbs"][-1]["message"] == "GET /error"


@pytest.mark.parametrize("status", [200, 404, 422])
def test_middleware_passes_through_responses_untouched(status):
    tracker, transport = make_tracker()
    mw = XrayRadarMiddleware(make_app(status=status), client=tracker)

    messages = asyncio.run(call_asgi(mw, http_scope()))

    assert status_of(messages) == status
    assert transport.events == []


def test_middleware_reports_5xx_only_when_opted_in():
    tracker, transport = make_tracker()
    mw = XrayRadarMiddleware(make_app(status=503), client=tracker)
    assert status_of(asyncio.run(call_asgi(mw, http_scope()))) == 503
    assert transport.events == []

    mw = XrayRadarMiddleware(make_app(status=503), client=tracker,
                             capture_server_errors=True)
    asyncio.run(call_asgi(mw, http_scope("/down")))
    assert len(transport.events) == 1
    event = transport.events[0]
    assert event["level"] == "error"
    assert event["message"] == "HTTP 503: GET /down"
    assert event["contexts"]["tags"]["http_status"] == "503"

    mw = XrayRadarMiddleware(make_app(status=404), client=tracker,
                             capture_server_errors=True)
    asyncio.run(call_asgi(mw, http_scope()))
    assert len(transport.events) == 1  # 4xx never reported


def test_middleware_passes_through_non_http_scopes():
    tracker, transport = make_tracker()
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["type"])

    mw = XrayRadarMiddleware(app, client=tracker)
    asyncio.run(mw({"type": "lifespan"}, None, None))
    assert seen == ["lifespan"]

    mw.client = None
    asyncio.run(mw(http_scope(), None, None))
    assert seen == ["lifespan", "http"]


def test_concurrent_requests_do_not_share_context():
    tracker, transport = make_tracker(send_default_pii=True)

    async def on_call(scope):
        tracker.set_user(id=scope["path"])
        tracker.add_breadcrumb(message=f"work {scope['path']}")
        await asyncio.sleep(0.01)  # interleave the two requests
        raise ValueError(scope["path"])

    mw = XrayRadarMiddleware(make_app(on_call=on_call), client=tracker)

    async def one(path):
        with pytest.raises(ValueError):
            await call_asgi(mw, http_scope(path))

    async def both():
        await asyncio.gather(one("/a"), one("/b"))

    asyncio.run(both())

    assert len(transport.events) == 2
    for event in transport.events:
        path = event["exception"]["values"][0]["value"]
        assert event["contexts"]["request"]["url"] == f"http://testserver{path}"
        assert event["contexts"]["user"]["id"] == path
        assert [b["message"] for b in event["breadcrumbs"]] == [
            f"GET {path}", f"work {path}"]

    # Nothing leaked into the process-wide context.
    assert tracker._context.request is None
    assert tracker._context.user is None
    assert tracker._breadcrumbs == []


def test_request_info_builds_url_and_filters_headers():
    info = _request_info({
        "type": "http",
        "scheme": "https",
        "path": "/api/x",
        "root_path": "/api",
        "query_string": b"q=1",
        "headers": [(b"cookie", b"s=1"), (b"x-a", b"1"), (b"x-a", b"2")],
        "server": ("example.com", 8443),
        "client": None,
    })
    assert info["url"] == "https://example.com:8443/api/x?q=1"
    assert info["headers"] == {"x-a": "1, 2"}
    assert info["env"]["REMOTE_ADDR"] == "unknown"
    assert info["env"]["SERVER_PORT"] == "8443"

    info = _request_info({"type": "websocket", "path": "/ws", "root_path": "/r",
                          "scheme": "wss"})
    assert info["url"] == "wss://localhost/r/ws"
    assert info["method"] == "WEBSOCKET"
    assert info["env"]["SERVER_PORT"] == "443"


def test_error_tracker_middleware_alias():
    assert ErrorTrackerMiddleware is XrayRadarMiddleware


# -- integration wiring --------------------------------------------------------


class FakeApp:
    def __init__(self):
        self.middlewares = []
        self.handlers = []

    def add_middleware(self, cls, **kwargs):
        self.middlewares.append((cls, kwargs))

    def add_exception_handler(self, *a):  # pragma: no cover - must not be called
        self.handlers.append(a)


def test_integration_adds_middleware_and_no_exception_handlers(monkeypatch):
    monkeypatch.setattr(fastapi_integration, "FastAPI", object)
    tracker, _ = make_tracker()
    app = FakeApp()

    integration = FastAPIIntegration(app, tracker)  # README form: (app, tracker)

    assert integration.client is tracker
    assert app.handlers == []
    assert app.middlewares == [
        (XrayRadarMiddleware, {"client": tracker, "capture_server_errors": False})]


def test_integration_init_app_later_and_options(monkeypatch):
    monkeypatch.setattr(fastapi_integration, "FastAPI", object)
    tracker, _ = make_tracker()
    app = FakeApp()

    integration = FastAPIIntegration()
    integration.init_app(app, client=tracker, capture_server_errors=True)
    assert app.middlewares[0][1]["capture_server_errors"] is True

    app2 = FakeApp()
    integration = fastapi_integration.init_fastapi_integration(
        app2, client=tracker, capture_server_errors=True)
    assert isinstance(integration, FastAPIIntegration)
    assert integration.client is tracker
    assert app2.middlewares[0][1] == {"client": tracker, "capture_server_errors": True}


def test_init_app_importerror_when_fastapi_missing(monkeypatch):
    monkeypatch.setattr(fastapi_integration, "FastAPI", None)
    with pytest.raises(ImportError):
        FastAPIIntegration().init_app(object(), client=ErrorTracker(debug=True))


# -- real FastAPI app ----------------------------------------------------------


def test_real_fastapi_keeps_status_codes_and_captures_errors():
    fastapi = pytest.importorskip("fastapi")
    from pydantic import BaseModel

    tracker, transport = make_tracker()
    app = fastapi.FastAPI()

    class Item(BaseModel):
        n: int

    @app.get("/missing")
    async def missing():
        raise fastapi.HTTPException(status_code=404, detail="nope")

    @app.get("/unauthorized")
    async def unauthorized():
        raise fastapi.HTTPException(status_code=401, detail="no")

    @app.post("/items")
    async def items(item: Item):
        return item

    @app.get("/teapot")
    async def teapot():
        raise KeyError("custom")

    @app.get("/boom")
    async def boom():
        raise RuntimeError("boom")

    @app.exception_handler(KeyError)
    async def handle_key_error(request, exc):
        return fastapi.responses.JSONResponse({"handled": True}, status_code=418)

    FastAPIIntegration(app, tracker)

    def request(path, method="GET"):
        return asyncio.run(call_asgi(app, http_scope(path, method=method,
                                                     headers=[(b"host", b"testserver")])))

    assert status_of(request("/missing")) == 404
    assert status_of(request("/unauthorized")) == 401
    assert status_of(request("/items", method="POST")) == 422
    assert status_of(request("/teapot")) == 418  # app's own handler still runs
    assert transport.events == []

    with pytest.raises(RuntimeError):
        request("/boom")
    assert len(transport.events) == 1
    assert transport.events[0]["exception"]["values"][0]["value"] == "boom"


def test_request_breadcrumb_has_no_query_string_without_pii():
    tracker, transport = make_tracker()
    mw = XrayRadarMiddleware(make_app(exc=RuntimeError("boom")), client=tracker)

    with pytest.raises(RuntimeError):
        asyncio.run(call_asgi(mw, http_scope(
            "/reset-password", query=b"token=secret&email=alice%40example.com")))

    event = transport.events[0]
    assert "token=secret" not in str(event)
    crumb = event["breadcrumbs"][0]
    assert crumb["data"]["url"] == "http://testserver/reset-password"
    assert crumb["data"]["query_string"] is None


def test_request_breadcrumb_keeps_query_string_with_pii():
    tracker, transport = make_tracker(send_default_pii=True)
    mw = XrayRadarMiddleware(make_app(exc=RuntimeError("boom")), client=tracker)

    with pytest.raises(RuntimeError):
        asyncio.run(call_asgi(mw, http_scope("/p", query=b"a=1")))

    crumb = transport.events[0]["breadcrumbs"][0]
    assert crumb["data"]["url"] == "http://testserver/p?a=1"
    assert crumb["data"]["query_string"] == "a=1"


def test_middleware_drops_ip_and_credential_headers_without_pii():
    tracker, transport = make_tracker()
    mw = XrayRadarMiddleware(make_app(exc=RuntimeError("boom")), client=tracker)
    headers = [(b"host", b"testserver"), (b"x-forwarded-for", b"203.0.113.7"),
               (b"proxy-authorization", b"Basic abc"), (b"user-agent", b"pytest")]

    with pytest.raises(RuntimeError):
        asyncio.run(call_asgi(mw, http_scope("/", headers=headers)))

    sent = transport.events[0]["contexts"]["request"]["headers"]
    assert sent == {"host": "testserver", "user-agent": "pytest"}


def test_middleware_keeps_ip_header_but_not_credentials_with_pii():
    tracker, transport = make_tracker(send_default_pii=True)
    mw = XrayRadarMiddleware(make_app(exc=RuntimeError("boom")), client=tracker)
    headers = [(b"host", b"testserver"), (b"x-forwarded-for", b"203.0.113.7"),
               (b"proxy-authorization", b"Basic abc")]

    with pytest.raises(RuntimeError):
        asyncio.run(call_asgi(mw, http_scope("/", headers=headers)))

    sent = transport.events[0]["contexts"]["request"]["headers"]
    assert sent == {"host": "testserver", "x-forwarded-for": "203.0.113.7"}
