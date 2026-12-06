# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- `pip-audit` in the `dev` extra is only installed on Python 3.11+. This drops the vulnerable filelock 4.1.0 that `uv.lock` kept for Python 3.10 (fixed filelock releases need 3.11). Contributor tooling only; nothing users install changes.

## [1.0.0] - 2026-12-07

### Fixed
- **Sending no longer blocks the caller.** With a DSN, events now go through a new `BackgroundTransport`: a daemon worker thread with a bounded queue (`queue_size`, default 100). When the queue is full, events are dropped and counted (`dropped_events`). `flush(timeout)` waits for the queue to drain and returns `False` on timeout. `close(timeout=2.0)` flushes before shutting down. The worker restarts after `fork()`, and sending falls back to inline if no thread can be started at interpreter shutdown.
- **FastAPI integration no longer turns 4xx responses into 500s.** It no longer registers exception handlers, so app-defined handlers stay in place. It now adds a pure ASGI middleware (`XrayRadarMiddleware`; `ErrorTrackerMiddleware` remains as an alias) that captures unhandled exceptions and re-raises them. Reporting 5xx responses that had no exception is opt-in via `capture_server_errors=True`.
- `capture_message` / `capture_exception` / `add_breadcrumb` accept string levels (`"warning"`); events were previously lost with `AttributeError`.
- **No more context leaking between events or requests.** Each event gets its own copy of the context, so `capture_*(**extra)` and `before_send` changes no longer stick to the global context. Request data, user, tags, extra and breadcrumbs are kept in a per-request scope stored in a `contextvars.ContextVar`. The Flask, Django and FastAPI integrations open one scope per request, which isolates threads and asyncio tasks.
- Fingerprints use the innermost *in-app* frame. In-app detection now recognises absolute `site-packages`/`dist-packages` paths and the standard library (it previously matched only relative prefixes).
- **Security:** HTTP breadcrumbs no longer send full URLs and query strings when `send_default_pii` is False. Before this fix, the request context had its query removed, but the request breadcrumb on the same event still carried it, which could expose reset tokens, OAuth codes or emails. The FastAPI, Flask and Django integrations no longer record the query, and the client now also strips `url` queries and `query_string` from all breadcrumbs (and scrubs breadcrumb messages) before sending.
- **Security:** client-IP headers set by proxies and CDNs (`X-Forwarded-For`, `X-Real-IP`, `Forwarded`, `CF-Connecting-IP`, `True-Client-IP` and similar) are now dropped when `send_default_pii` is False. Before this fix, end-user IPs reached the server through these headers even though `REMOTE_ADDR` was stripped.
- **Security:** all integrations now share one credential-header filter (`xrayradar.scrubbing.filter_headers`). It adds Proxy-Authorization, X-Auth-Token and CSRF-token headers to the list. DRF and Graphene previously recorded headers unfiltered, so with `send_default_pii=True` they sent Authorization and Cookie values.
- The logging integration ignores the SDK's own `xrayradar.*` log records and doesn't re-enter while capturing. Previously the transport's "queue full" and "failed to send" warnings could be captured as events, causing a recursion or an endless event loop. Those warnings are now logged only on the 1st, 10th, 100th, ... occurrence.
- Without `send_default_pii`, the event fingerprint is scrubbed as well. `capture_message` uses the message as the fingerprint, so it could carry database values.
- The scrubber now also handles expression-index keys such as `Key (lower(email::text))=(...)`.
- `BackgroundTransport` copies each event before queueing it, so later changes by the caller can't alter or break the payload. `flush()` also flushes the wrapped transport. `close()` keeps within its timeout and doesn't close the HTTP session while the worker is still sending.
- Integrations that aren't given a client now use the configured tracker (`xrayradar.resolve_client`). Previously they called `ErrorTracker()`, which reset the singleton with no DSN and disabled tracking.
- The exit handler is registered once per process instead of on every `ErrorTracker(...)` call, so shutdown no longer waits once per registration.
- Flask: errors that end an app context outside a request (CLI commands, `with app.app_context():` jobs) are reported again, while request errors are still reported only once. Per-request scope tokens are kept as a stack, so registering the integration twice no longer leaves a stale scope on the thread.
- Django: the middleware now records the request context and the authenticated user on each request's scope.
- `new_scope()` / `push_scope()` start with a copy of the surrounding scope; pass `isolated=True` for an empty one. `pop_scope()` tolerates a token that was already used.
- `capture_*(tags={...})` skips `None` values.
- FastAPI: `SERVER_NAME` is parsed correctly for IPv6 hosts, and the `root_path` prefix check no longer matches partial path segments.
- The Django middleware no longer calls a blocking `flush(timeout=1.0)` on every captured exception.
- Flask: an unhandled exception is reported once (by `got_request_exception`), not again on app-context teardown.

### Added
- `ErrorTracker.new_scope()`, `push_scope()`, `pop_scope()`, `get_scope()`.
- `xrayradar.scrubbing.scrub_text`. Without `send_default_pii`, database values in the event message and exception value are replaced with `[Filtered]`: PostgreSQL `Key (...)=(...)` and `Failing row contains (...)`, and SQLAlchemy `[parameters: ...]`.
- `capture_*(tags={...})` merges into the event's tags (previously stored under `extra["tags"]`). **Breaking** for `before_send` hooks that read `event.contexts.extra["tags"]`.
- `FastAPIIntegration(app, client)` accepts the client as the second argument, as the README shows.

### Changed
- Default HTTP timeout lowered from 10 s to 5 s (`HttpTransport` and `Config` / `XRAYRADAR_TIMEOUT`).
- Request bodies (`request.data`) are dropped unless `send_default_pii=True`.
- Sampling uses `random.random()` instead of creating a `SystemRandom` per event.
- README: documented all `ErrorTracker` parameters, including transport kwargs, `send_default_pii` and `queue_size`. Also documented background sending and flushing, the `sys.excepthook` replacement, how to disable the SDK, per-request scopes, the new FastAPI behaviour, and a `before_send` scrubbing example.
- `fastapi` added to the `dev` extra so CI runs the real-FastAPI integration test.
- Upgraded all locked dependencies in `uv.lock`.
- Runtime and framework minimums are unchanged from 0.5.1 (`requests>=2.25.0`, `python-json-logger>=2.0.0`, Flask 2.0+, Django 3.0+, DRF 3.14+, FastAPI 0.68+, Graphene 3.0+), so upgrading the SDK never forces an upgrade of your stack. The test suite passes against these lowest versions.
- Dev tooling in the `dev` extra (pytest, black, flake8, mypy, bandit, pip-audit) now requires current releases; it is only installed by contributors.
- Build requires `setuptools>=77`. The license is now declared as an SPDX expression (`license = "MIT"`, `license-files`), replacing the deprecated table form and the license classifier.

## [0.5.1] - 2026-11-14

### Added
- Project URLs in package metadata (Homepage, Repository, Issues, Changelog, Developer, Company) so they appear in the PyPI sidebar.
- Maintainer credit line in the README.

### Changed
- CI: updated GitHub Actions to their latest major versions (checkout v7, setup-python v7, upload-artifact v7, download-artifact v8, configure-pages v6, upload-pages-artifact v5, deploy-pages v5).

## [0.5.0] - 2026-10-29

### Added
- Support for Python 3.14 and 3.15 (classifiers, CI matrix, README badge).

### Removed
- Dropped support for Python 3.8 and 3.9; the minimum supported version is now Python 3.10.

### Changed
- Update locked dependencies in uv.lock to pick up security fixes.

## [0.4.1] - 2026-02-16

### Changed
- Update CHANGELOG.md and README.md for repository name change to XrayRadar-Python-SDK; adjust example DSN URL for consistency.

## [0.4.0] - 2026-02-01

### Added
- **Breadcrumbs Support**: Comprehensive breadcrumb tracking for debugging context
  - `add_breadcrumb()` method with support for message, category, level, type, data, and timestamp
  - Configurable `max_breadcrumbs` setting (default: 100)
  - Breadcrumb types: default, http, navigation, ui, console, error, query, user
  - Automatic breadcrumb clearing at request start in framework middleware
- **Automatic HTTP Breadcrumbs**: Framework integrations now automatically capture HTTP requests as breadcrumbs
  - Django middleware captures incoming requests with method, URL, path, and query string
  - FastAPI middleware captures incoming requests
  - Flask integration captures incoming requests
- **Console Breadcrumbs via Logging**: New `capture_as_breadcrumbs` parameter in `LoggingIntegration`
  - When enabled, Python log messages are captured as "console" type breadcrumbs instead of full events
  - Log breadcrumbs appear in the error timeline with proper level mapping
  - `setup_logging()` helper function supports `capture_as_breadcrumbs` parameter
- Manual breadcrumb examples for server-side user action tracking (UI type)
- Breadcrumb documentation with automatic capture examples and manual usage patterns
- Example file: `examples/console_breadcrumb_example.py`


### Changed
- Enhanced `LoggingHandler` to support both event capture and breadcrumb modes
- Updated all framework middleware to automatically clear and capture breadcrumbs per request
- Improved documentation with breadcrumb workflow examples and configuration options

## [0.3.0] - 2026-01-25

### Added
- Python Logging Integration: New `LoggingIntegration` class and `setup_logging()` function to automatically capture log messages from Python's `logging` module
  - Configurable log level filtering (default: WARNING and above)
  - Logger name prefix filtering
  - Logger exclusion support
  - Automatic mapping of Python logging levels to XrayRadar levels
  - Exception capture from log records with `exc_info`
- Enhanced error messages with context and actionable guidance:
  - DSN parsing errors now include expected format examples
  - HTTP status code errors include specific troubleshooting steps
  - Configuration validation errors include expected value ranges
- Comprehensive test coverage for logging integration (26 test cases)
- Example usage file: `examples/logging_example.py`
- Logging integration section in README with usage examples
- Improved exception documentation with examples

### Changed
- Improved error messages in `TransportError`, `InvalidDsnError`, and `ConfigurationError` exceptions
- Enhanced HTTP transport error messages with status-code-specific guidance (401, 403, 404, 500+)

## [0.2.0] - 2026-01-18

### Added
- Graphene Integration: Support for GraphQL error tracking via Graphene
  - `GrapheneIntegration` class for automatic exception capture in GraphQL resolvers
  - Middleware support for GraphQL views
- Django REST Framework (DRF) Integration: Support for DRF exception handling
  - `make_drf_exception_handler()` function to wrap DRF exception handlers
  - Automatic error reporting for DRF API exceptions
- Comprehensive test coverage for Graphene and DRF integrations (2 test cases for Graphene, 5 test cases for DRF)
- Integration examples and usage documentation in README for both Graphene and DRF integrations

## [0.1.0] - 2026-01-13

### Added
- Initial public release: Production-ready Python error tracking SDK for XrayRadar
- `ErrorTracker` client with DSN-based configuration
- Exception capture with stack traces, fingerprints, breadcrumbs, tags, and extra context
- Environment variable configuration support:
  - `XRAYRADAR_DSN`: Data Source Name
  - `XRAYRADAR_ENVIRONMENT`: Environment name (development, staging, production)
  - `XRAYRADAR_RELEASE`: Release version
  - `XRAYRADAR_SAMPLE_RATE`: Sampling rate (0.0 to 1.0)
  - `XRAYRADAR_SEND_DEFAULT_PII`: Enable/disable PII collection
  - `XRAYRADAR_AUTH_TOKEN`: Authentication token (required)
- Privacy-first defaults: PII is not sent unless explicitly enabled (`send_default_pii=True` or `XRAYRADAR_SEND_DEFAULT_PII=true`)
- Automatic filtering of sensitive headers (`Authorization`, `Cookie`, `Set-Cookie`, `X-Api-Key`, `X-Forwarded-Authorization`)
- DSN secrets redaction in error messages
- Transport error messages that avoid leaking large server response bodies
- Flask Integration: `FlaskIntegration` class with automatic exception capture, request context handling, breadcrumb collection, and safe header filtering
- Django Integration: `DjangoIntegration` class with middleware support, automatic exception capture, request context handling, and Django settings integration
- FastAPI Integration: `FastAPIIntegration` class with exception handlers, middleware support, and request validation error handling
- CI test workflow with Python version matrix (3.8, 3.9, 3.10, 3.11, 3.12, 3.13)
- Security scanning in CI with `bandit` for static security analysis and `pip-audit` for dependency vulnerability scanning
- PyPI publishing workflow via GitHub Actions with Trusted Publishing / OIDC-ready PyPI environment and automated version management


[1.0.0]: https://github.com/KingPegasus/XrayRadar-Python-SDK/compare/v0.5.1...v1.0.0
[0.5.1]: https://github.com/KingPegasus/XrayRadar-Python-SDK/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/KingPegasus/XrayRadar-Python-SDK/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/KingPegasus/XrayRadar-Python-SDK/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/KingPegasus/XrayRadar-Python-SDK/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/KingPegasus/XrayRadar-Python-SDK/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/KingPegasus/XrayRadar-Python-SDK/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/KingPegasus/XrayRadar-Python-SDK/releases/tag/v0.1.0
