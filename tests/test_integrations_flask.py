import importlib
import sys
from types import SimpleNamespace

import pytest

from xrayradar.client import ErrorTracker
from xrayradar.integrations.flask import FlaskIntegration


def test_flask_integration_captures_exception(monkeypatch):
    captured = {}

    class FakeClient:
        def capture_exception(self, exc, request=None, tags=None, **kwargs):
            captured["exc"] = exc
            captured["request"] = request
            captured["tags"] = tags
            return "event-id"

    class DummyFlaskRequest:
        method = "GET"
        path = "/error"
        url = "http://testserver/error"
        remote_addr = "127.0.0.1"
        query_string = b"a=1"
        headers = {"User-Agent": "pytest", "Authorization": "Bearer secret"}
        environ = {"SERVER_PORT": "8000"}
        host = "testserver"

    import xrayradar.integrations.flask as flask_mod

    monkeypatch.setattr(flask_mod, "request", DummyFlaskRequest)

    integration = FlaskIntegration(flask_app=None, client=None)
    integration.client = FakeClient()  # type: ignore[assignment]

    exc = ZeroDivisionError("boom")
    integration._handle_exception(None, exc)

    assert isinstance(captured.get("exc"), ZeroDivisionError)
    assert captured["tags"]["framework"] == "flask"
    assert captured["request"]["url"] == "http://testserver/error"
    assert "Authorization" not in captured["request"]["headers"]


def test_flask_integration_init_app_raises_when_flask_missing(monkeypatch):
    import xrayradar.integrations.flask as flask_mod

    integration = FlaskIntegration(flask_app=None, client=None)
    monkeypatch.setattr(flask_mod, "Flask", None)

    with pytest.raises(ImportError):
        integration.init_app(object(), client=object()
                             )  # type: ignore[arg-type]


def test_flask_integration_init_app_and_request_started_and_teardown(monkeypatch):
    # Provide a fake Flask module + signals so the integration can wire itself.
    class FakeSignal:
        def __init__(self):
            self.connections = []

        def connect(self, handler, app):
            self.connections.append((handler, app))

    got_sig = FakeSignal()
    started_sig = FakeSignal()

    class FakeFlaskApp:
        def __init__(self):
            self._teardown_fns = []
            self._appctx_teardown_fns = []

        def teardown_request(self, fn):
            self._teardown_fns.append(fn)
            return fn

        def teardown_appcontext(self, fn):
            self._appctx_teardown_fns.append(fn)
            return fn

    class FakeG(dict):
        def __setattr__(self, key, value):
            self[key] = value

    class DummyFlaskRequest:
        method = "GET"
        path = "/x"
        url = "http://testserver/x?a=1"
        remote_addr = "127.0.0.1"
        query_string = b"a=1"
        headers = {"User-Agent": "pytest",
                   "Authorization": "Bearer secret", "X": "1"}
        environ = {"SERVER_PORT": "8000"}
        host = "testserver"

    fake_g = FakeG()
    flask_pkg = SimpleNamespace(
        Flask=FakeFlaskApp, request=DummyFlaskRequest, g=fake_g)
    flask_signals_pkg = SimpleNamespace(
        got_request_exception=got_sig,
        request_started=started_sig,
    )

    monkeypatch.setitem(sys.modules, "flask", flask_pkg)
    monkeypatch.setitem(sys.modules, "flask.signals", flask_signals_pkg)

    import xrayradar.integrations.flask as flask_mod
    importlib.reload(flask_mod)

    captured = {"calls": []}

    class FakeClient:
        def push_scope(self, isolated=False):
            captured["calls"].append(("push_scope", isolated))
            return "token"

        def pop_scope(self, token):
            captured["calls"].append(("pop_scope", token))

        def add_breadcrumb(self, **kwargs):
            captured["calls"].append(("add_breadcrumb", kwargs))

        def set_context(self, ctx_type, ctx_data):
            captured["calls"].append(("set_context", ctx_type, ctx_data))

        def capture_exception(self, exc, request=None, tags=None, **kwargs):
            captured["calls"].append(
                ("capture_exception", type(exc), request, tags))

    app = flask_mod.Flask()
    integration = flask_mod.FlaskIntegration(
        flask_app=app, client=FakeClient())

    assert len(got_sig.connections) == 1
    assert len(started_sig.connections) == 1
    assert len(app._teardown_fns) == 1

    # Exercise request_started handler.
    integration._handle_request_started(app)
    assert ("push_scope", True) in captured["calls"]
    assert fake_g["_xrayradar_scope_tokens"] == ["token"]
    assert any(c[0] == "add_breadcrumb" for c in captured["calls"]
               if isinstance(c, tuple))
    ctx_calls = [c for c in captured["calls"]
                 if isinstance(c, tuple) and c[0] == "set_context"]
    assert ctx_calls
    _, ctx_type, ctx_data = ctx_calls[-1]
    assert ctx_type == "request"
    assert "Authorization" not in ctx_data["headers"]

    # Teardown pops the request scope (and doesn't report the error twice:
    # got_request_exception already does).
    app._teardown_fns[0](RuntimeError("boom"))
    assert ("pop_scope", "token") in captured["calls"]
    assert fake_g["_xrayradar_scope_tokens"] == []
    assert not any(c[0] == "capture_exception" for c in captured["calls"]
                   if isinstance(c, tuple))

    def captures():
        return [c for c in captured["calls"]
                if isinstance(c, tuple) and c[0] == "capture_exception"]

    # A request error is reported once: by got_request_exception, then skipped
    # by the app-context teardown.
    request_error = RuntimeError("boom")
    integration._handle_exception(app, request_error)
    assert len(captures()) == 1
    app._appctx_teardown_fns[0](request_error)
    assert len(captures()) == 1

    # An error in an app context outside a request (CLI, jobs) is reported.
    app._appctx_teardown_fns[0](ValueError("cli"))
    assert len(captures()) == 2
    assert captures()[-1][1] is ValueError
    app._appctx_teardown_fns[0](None)
    assert len(captures()) == 2

    # Exercise early return when no client (line 114).
    integration.client = None
    integration._handle_exception(app, RuntimeError("x"))


def test_init_flask_integration_returns_instance(monkeypatch):
    # Ensure wrapper returns integration instance.
    import xrayradar.integrations.flask as flask_mod

    class FakeFlaskApp:
        def teardown_request(self, fn):
            return fn

        def teardown_appcontext(self, fn):
            return fn

    # Avoid real signal wiring.
    flask_mod.got_request_exception = SimpleNamespace(
        connect=lambda *a, **k: None)
    flask_mod.request_started = SimpleNamespace(connect=lambda *a, **k: None)
    flask_mod.Flask = FakeFlaskApp

    integration = flask_mod.init_flask_integration(
        FakeFlaskApp(), client=ErrorTracker(debug=True))
    assert isinstance(integration, flask_mod.FlaskIntegration)


def test_flask_handle_request_started_no_request_is_noop(monkeypatch):
    import xrayradar.integrations.flask as flask_mod

    integration = FlaskIntegration(flask_app=None, client=None)
    integration.client = ErrorTracker(debug=True)
    monkeypatch.setattr(flask_mod, "request", None)

    # Should just return without doing anything.
    integration._handle_request_started(None)
