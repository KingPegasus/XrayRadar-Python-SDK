import threading
import time

import pytest

from xrayradar.client import ErrorTracker
from xrayradar.transport import (
    DEFAULT_TIMEOUT,
    BackgroundTransport,
    HttpTransport,
    Transport,
)


class SlowTransport(Transport):
    def __init__(self, delay=0.0, fail=False):
        self.delay = delay
        self.fail = fail
        self.sent = []
        self.closed = False
        self.gate = threading.Event()
        self.gate.set()

    def send_event(self, event_data):
        self.gate.wait()
        time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("endpoint down")
        self.sent.append(event_data)

    def flush(self, timeout=None):
        pass

    def close(self):
        self.closed = True


def test_send_event_does_not_block_caller():
    inner = SlowTransport(delay=0.5)
    bg = BackgroundTransport(inner)

    start = time.monotonic()
    bg.send_event({"n": 1})
    assert time.monotonic() - start < 0.1

    assert bg.flush(timeout=5) is True
    assert inner.sent == [{"n": 1}]
    bg.close()


def test_flush_times_out_and_returns_false():
    inner = SlowTransport()
    inner.gate.clear()
    bg = BackgroundTransport(inner)
    bg.send_event({"n": 1})

    start = time.monotonic()
    assert bg.flush(timeout=0.1) is False
    assert time.monotonic() - start < 1

    inner.gate.set()
    assert bg.flush(timeout=5) is True
    bg.close()


def test_full_queue_drops_and_counts_events():
    inner = SlowTransport()
    inner.gate.clear()
    bg = BackgroundTransport(inner, queue_size=2)

    for i in range(10):
        bg.send_event({"n": i})

    # One event may already be held by the worker, the queue holds two more.
    assert bg.dropped_events >= 7
    inner.gate.set()
    assert bg.flush(timeout=5) is True
    assert len(inner.sent) + bg.dropped_events == 10
    bg.close()


def test_worker_survives_send_errors(caplog):
    inner = SlowTransport(fail=True)
    bg = BackgroundTransport(inner)
    bg.send_event({"n": 1})
    assert bg.flush(timeout=5) is True

    inner.fail = False
    bg.send_event({"n": 2})
    assert bg.flush(timeout=5) is True
    assert inner.sent == [{"n": 2}]
    assert "endpoint down" in caplog.text
    bg.close()


def test_close_flushes_stops_worker_and_closes_inner():
    inner = SlowTransport(delay=0.05)
    bg = BackgroundTransport(inner)
    bg.send_event({"n": 1})
    bg.close()

    assert inner.sent == [{"n": 1}]
    assert inner.closed is True
    bg._thread.join(timeout=2)
    assert not bg._thread.is_alive()

    bg.send_event({"n": 2})  # ignored after close
    bg.close()  # idempotent
    assert inner.sent == [{"n": 1}]


def test_flush_without_events_returns_immediately():
    bg = BackgroundTransport(SlowTransport())
    assert bg.flush(timeout=0) is True
    assert bg.flush() is True


def test_falls_back_to_inline_send_when_thread_cannot_start(monkeypatch):
    inner = SlowTransport()
    bg = BackgroundTransport(inner)

    def refuse(self):
        raise RuntimeError("can't create new thread at interpreter shutdown")

    monkeypatch.setattr(threading.Thread, "start", refuse)
    bg.send_event({"n": 1})
    assert inner.sent == [{"n": 1}]


def test_restarts_worker_after_fork(monkeypatch):
    import xrayradar.transport as transport_mod

    inner = SlowTransport()
    bg = BackgroundTransport(inner)
    bg.send_event({"n": 1})
    bg.flush(timeout=5)
    old_queue = bg._queue

    real_pid = transport_mod.os.getpid()
    monkeypatch.setattr(transport_mod.os, "getpid", lambda: real_pid + 1)
    assert bg.flush(timeout=0) is True  # parent queue isn't ours: nothing to wait for
    bg.send_event({"n": 2})
    assert bg._queue is not old_queue
    assert bg.flush(timeout=5) is True
    assert inner.sent == [{"n": 1}, {"n": 2}]
    bg.close()


def test_invalid_queue_size():
    with pytest.raises(ValueError):
        BackgroundTransport(SlowTransport(), queue_size=0)


def test_default_http_timeout_is_short():
    assert DEFAULT_TIMEOUT <= 5.0
    assert HttpTransport("http://localhost/1").timeout == DEFAULT_TIMEOUT


def test_client_with_dsn_queues_and_flushes(monkeypatch):
    sent = []
    gate = threading.Event()

    def fake_send(self, event_data):
        gate.wait(5)
        sent.append(event_data)

    monkeypatch.setattr(HttpTransport, "send_event", fake_send)
    tracker = ErrorTracker(dsn="http://localhost/1", queue_size=5,
                           auto_enabling_integrations=False)
    assert isinstance(tracker._transport, BackgroundTransport)
    assert tracker._transport.queue_size == 5

    start = time.monotonic()
    assert tracker.capture_message("hello") is not None
    assert time.monotonic() - start < 0.5  # did not wait for the endpoint
    assert tracker.flush(timeout=0.05) is False

    gate.set()
    assert tracker.flush(timeout=5) is True
    assert sent[0]["message"] == "hello"
    tracker.close()


def test_reinit_closes_previous_background_transport(monkeypatch):
    monkeypatch.setattr(HttpTransport, "send_event", lambda self, data: None)
    tracker = ErrorTracker(dsn="http://localhost/1", auto_enabling_integrations=False)
    old = tracker._transport
    ErrorTracker(debug=True)
    assert old._closed is True
