# XrayRadar Python SDK

[![PyPI version](https://img.shields.io/pypi/v/xrayradar?style=flat-square)](https://pypi.org/project/xrayradar/)
![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue?style=flat-square)
[![CI](https://img.shields.io/github/actions/workflow/status/KingPegasus/XrayRadar-Python-SDK/ci.yml?label=CI&style=flat-square)](https://github.com/KingPegasus/XrayRadar-Python-SDK/actions/workflows/ci.yml)
[![Coverage](https://img.shields.io/badge/coverage-100%25-brightgreen?style=flat-square)](https://kingpegasus.github.io/XrayRadar-Python-SDK/)

**Official Python SDK for XrayRadar** — Capture, track, and monitor errors in your Python applications with ease.

XrayRadar is a powerful error tracking and monitoring platform that helps you identify, debug, and resolve issues in your applications. This SDK provides seamless integration with XrayRadar's error tracking service, enabling automatic exception capture, rich context collection, and real-time error monitoring.

## Features

- **Automatic Exception Capture**: Automatically captures uncaught exceptions from your application
- **Manual Error Reporting**: Capture exceptions and messages manually with full control
- **Rich Context**: Collects breadcrumbs, tags, user data, and custom context for better debugging
- **Framework Integrations**: Built-in integrations for Flask, Django, FastAPI, Graphene (GraphQL), Django REST Framework (DRF), and Python Logging
- **Logging Integration**: Capture Python logging module messages and send them to XrayRadar automatically
- **Flexible Transport**: HTTP transport with retry logic and rate limiting for reliable delivery
- **Sampling**: Configurable sampling to reduce noise and control event volume
- **Privacy-First**: Default PII protection with opt-in for sensitive data
- **Debug Mode**: Console output for development and testing
- **Configuration**: Environment variables and file-based configuration for flexible setup
- **Clear Error Messages**: Helpful, actionable error messages to quickly resolve configuration and runtime issues

## Prerequisites

Before using the XrayRadar Python SDK, you need to:

1. **Sign up for XrayRadar**: Create an account at [XrayRadar](https://xrayradar.com)
2. **Create a Project**: After signing up, create a new project in your XrayRadar dashboard
3. **Get Your DSN**: Copy your project's DSN (Data Source Name) from the project settings. The DSN format is: `https://xrayradar.com/your_project_id`
4. **Get Your Token**: Obtain your authentication token from your project settings. This token is required for authenticating requests to the XrayRadar server

Once you have your DSN and token, you're ready to integrate the SDK into your application.

## Installation

```bash
pip install xrayradar
```

### Optional dependencies for framework integrations:

```bash
# For Flask
pip install xrayradar[flask]

# For Django
pip install xrayradar[django]

# For FastAPI
pip install xrayradar[fastapi]

# For Graphene (GraphQL)
pip install xrayradar[graphene]

# For Django REST Framework
pip install xrayradar[drf]

# For development
pip install xrayradar[dev]

# Several at once
pip install "xrayradar[django,drf]"
```

### Supported versions

**Python:** 3.10, 3.11, 3.12, 3.13, 3.14 and 3.15 (CPython; tested in CI on all six).

| Install | Package | Minimum version |
|---|---|---|
| `xrayradar` | requests | 2.25.0 |
| | python-json-logger | 2.0.0 |
| `xrayradar[flask]` | Flask | 2.0.0 |
| `xrayradar[django]` | Django | 3.0 |
| `xrayradar[drf]` | Django REST Framework | 3.14.0 |
| `xrayradar[fastapi]` | FastAPI | 0.68.0 |
| `xrayradar[graphene]` | Graphene | 3.0 |

These are minimum versions; any newer release works too. The SDK keeps these
floors low on purpose, so adding or upgrading it never forces you to upgrade your
framework. The test suite runs against both the lowest and the latest versions.

The extras only add the framework as a dependency: the integrations are plain
modules, so `pip install xrayradar` alone is enough if your app already has the
framework installed. Pick a framework version that supports your Python version
(for example, Django 3.0 predates Python 3.10, so use a Django release that supports it).

The FastAPI integration is a pure ASGI middleware, so it also works with plain
Starlette apps.

## Quick Start

### Basic Usage

```python
import xrayradar
from xrayradar import ErrorTracker

# Initialize the SDK with your XrayRadar DSN
# Replace with your actual DSN from your XrayRadar project settings
tracker = ErrorTracker(
    dsn="https://xrayradar.com/your_project_id",  # Your XrayRadar DSN
    environment="production",
    release="1.0.0",
)

# Privacy-first by default (recommended)
# The SDK avoids sending default PII (IP address, query strings, auth/cookie headers).
# If you want to send default PII, explicitly opt in:
# tracker = ErrorTracker(dsn="...", send_default_pii=True)

# Capture an exception
try:
    1 / 0
except Exception as e:
    tracker.capture_exception(e)

# Or use the global client (recommended for simple applications)
xrayradar.init(
    dsn="https://xrayradar.com/your_project_id",  # Your XrayRadar DSN
    environment="production",
)

try:
    1 / 0
except Exception:
    xrayradar.capture_exception()
```

### Environment Variables

You can configure the SDK using environment variables. This is especially useful for deployment and different environments:

```bash
# Required: Your XrayRadar project DSN
export XRAYRADAR_DSN="https://xrayradar.com/your_project_id"

# Required: Authentication token for XrayRadar
export XRAYRADAR_AUTH_TOKEN="your_token"

# Optional: Environment and release information
export XRAYRADAR_ENVIRONMENT="production"
export XRAYRADAR_RELEASE="1.0.0"

# Optional: Sampling and privacy settings
export XRAYRADAR_SAMPLE_RATE="0.5"  # Send 50% of events (0.0 to 1.0)
export XRAYRADAR_SEND_DEFAULT_PII="false"  # Privacy-first by default

```

> `ErrorTracker()` itself reads `XRAYRADAR_ENVIRONMENT`, `XRAYRADAR_RELEASE`,
> `XRAYRADAR_SERVER_NAME`, `XRAYRADAR_SEND_DEFAULT_PII` and `XRAYRADAR_AUTH_TOKEN`.
> The DSN and sample rate must be passed explicitly (for example
> `ErrorTracker(dsn=os.getenv("XRAYRADAR_DSN"))`), or loaded with `xrayradar.config.load_config()`.

### How events are sent

With a DSN, events are sent by a background thread, so `capture_exception()` and
`capture_message()` never wait for the network, including inside `async def` code.

- Events wait in a bounded queue (`queue_size`, default 100). When it is full, new
  events are dropped and counted in `tracker._transport.dropped_events`.
- Each HTTP request times out after `timeout` seconds (default 5).
- `tracker.flush(timeout=None)` waits until the queue is empty. It returns `False`
  if the timeout runs out first. `tracker.close()` flushes for up to 2 seconds and
  also runs automatically at interpreter exit.
- In short-lived scripts and serverless handlers, call `tracker.flush(timeout=2)`
  before the process exits.

### Uncaught exceptions

When a DSN is set and `auto_enabling_integrations=True` (the default), the SDK
replaces `sys.excepthook`, so uncaught exceptions in the main thread are reported
before the default hook prints them. Pass `auto_enabling_integrations=False` to
keep your own `sys.excepthook`.

### Disabling the SDK

With no DSN (`dsn=None` or `dsn=""`), no `debug` flag and no custom `transport`,
the tracker is disabled: every capture call is a no-op and nothing is sent. A
common pattern:

```python
tracker = ErrorTracker(dsn=os.getenv("XRAYRADAR_DSN", ""))  # unset → disabled
```

### Authentication

XrayRadar requires authentication to ensure secure error reporting. The SDK automatically sends your authentication token in the request header:

- Header: `X-Xrayradar-Token: <your_token>`

You can provide your authentication token in two ways:

**Option 1: Environment Variable** (Recommended for production)

```bash
export XRAYRADAR_AUTH_TOKEN="your_token_here"
```

**Option 2: Explicit Configuration**

```python
from xrayradar import ErrorTracker

tracker = ErrorTracker(
    dsn="https://xrayradar.com/your_project_id",
    auth_token="your_token_here",
)
```

> **Note**: Your authentication token can be found in your XrayRadar project settings. Keep your token secure and never commit it to version control.

## Privacy

By default, `xrayradar` is privacy-first:

- Default PII (such as IP address) is not sent, including client IPs in proxy headers
  (`X-Forwarded-For`, `X-Real-IP`, `Forwarded`, `CF-Connecting-IP`, `True-Client-IP`, ...).
- Query strings are stripped, from the request context and from breadcrumb URLs.
- Credential headers (Authorization, Proxy-Authorization, Cookie, Set-Cookie, X-Api-Key,
  X-Auth-Token, CSRF tokens) are always filtered, even with `send_default_pii=True`.
- Request bodies (`request.data`) are never sent.
- Values that databases echo into error messages are replaced with `[Filtered]`
  in the event message and exception value. This covers PostgreSQL
  `Key (email)=(...)` and `Failing row contains (...)`, and SQLAlchemy
  `[parameters: ...]`.

If you want the SDK to include default PII, opt in:

```python
tracker = ErrorTracker(
    dsn="https://xrayradar.com/your_project_id",
    send_default_pii=True
)
```

Other messages can carry personal data too. Use `before_send` to scrub them:

```python
import re
from xrayradar import ErrorTracker
from xrayradar.scrubbing import scrub_text

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")

def scrub(event):
    event.message = EMAIL.sub("[email]", event.message)
    if event.exception:
        event.exception.value = EMAIL.sub("[email]", scrub_text(event.exception.value))
    return event

tracker = ErrorTracker(dsn="https://xrayradar.com/your_project_id", before_send=scrub)
```

### Per-request isolation

The Flask, Django and FastAPI integrations open a separate *scope* for each request.
Request data, `set_user()`, `set_tag()`, `set_extra()` and breadcrumbs inside a request
apply only to that request, even with concurrent threads or asyncio tasks. Outside any
scope, these calls set process-wide values that are added to every event.

You can open a scope yourself, for background jobs for example:

```python
with tracker.new_scope():
    tracker.set_user(id=job.user_id)
    tracker.add_breadcrumb("job started", category="job")
    run(job)  # changes made here are discarded when the block exits
```

A `new_scope()` block starts with a copy of the surrounding scope, so inside a request
it keeps the request's context and user. Pass `new_scope(isolated=True)` to start from
an empty scope.

Integrations that aren't given a client use the tracker you configured with
`xrayradar.init()`, or the existing `ErrorTracker` instance, without reconfiguring it.

## Framework Integrations

### Flask

```python
from flask import Flask
from xrayradar import ErrorTracker
from xrayradar.integrations import FlaskIntegration

app = Flask(__name__)

# Initialize error tracker with your XrayRadar DSN
tracker = ErrorTracker(dsn="https://xrayradar.com/your_project_id")

# Setup Flask integration
flask_integration = FlaskIntegration(app, tracker)

@app.route('/')
def hello():
    return "Hello, World!"

@app.route('/error')
def error():
    # This will be automatically captured
    raise ValueError("Something went wrong!")
```

### Django

Add the middleware to your Django settings. The middleware gives each request its own scope:

```python
# settings.py
# Set XRAYRADAR_DSN and XRAYRADAR_AUTH_TOKEN in env or here
import xrayradar
from xrayradar.integrations.django import init_django_integration

XRAYRADAR_DSN = "https://xrayradar.com/your_project_id"
XRAYRADAR_AUTH_TOKEN = "your_token_here"

client = xrayradar.init(
    dsn=XRAYRADAR_DSN,
    auth_token=XRAYRADAR_AUTH_TOKEN
)
init_django_integration(client)

MIDDLEWARE = [
    'xrayradar.integrations.django.ErrorTrackerMiddleware',
    # ... other middleware
]
```

### Graphene (GraphQL)

GraphQL frameworks often catch resolver exceptions and return them as part of the GraphQL response, so Django's normal exception hooks may not see them.

Use the Graphene middleware to capture resolver exceptions (Queries and Mutations):

```python
from xrayradar.integrations.graphene import GrapheneIntegration

graphql_middleware = [GrapheneIntegration()]

# Example usage with GraphQLView / FileUploadGraphQLView:
# FileUploadGraphQLView.as_view(schema=schema, middleware=graphql_middleware)
```

### Django REST Framework (DRF)

DRF exceptions are typically handled and converted into responses by the DRF exception handler. Use the handler wrapper to report server-side errors.

```python
from xrayradar.integrations.drf import make_drf_exception_handler

REST_FRAMEWORK = {
    "EXCEPTION_HANDLER": make_drf_exception_handler(),
}
```

### FastAPI

```python
from fastapi import FastAPI
from xrayradar import ErrorTracker
from xrayradar.integrations import FastAPIIntegration

app = FastAPI()

# Initialize error tracker with your XrayRadar DSN
tracker = ErrorTracker(dsn="https://xrayradar.com/your_project_id")

# Setup FastAPI integration (adds a pure ASGI middleware)
FastAPIIntegration(app, tracker)
# or: integration = FastAPIIntegration(); integration.init_app(app, client=tracker)

@app.get("/")
async def root():
    return {"message": "Hello World"}

@app.get("/error")
async def error():
    # This will be automatically captured
    raise ValueError("Something went wrong!")
```

The integration only reports **unhandled** exceptions, then re-raises them unchanged.
It registers no exception handlers, so your own handlers and FastAPI's default
responses keep working: `HTTPException(404)` is still a 404 and validation errors
are still 422. To also report 5xx responses that were returned without an exception
(for example `HTTPException(503)`), opt in:

```python
FastAPIIntegration(app, tracker, capture_server_errors=True)
```

4xx responses are never reported. The middleware also works on plain Starlette
apps: `app.add_middleware(XrayRadarMiddleware, client=tracker)` (import it from
`xrayradar.integrations.fastapi`).

### Python Logging

Capture log messages from Python's `logging` module and send them to XrayRadar:

```python
import logging
from xrayradar import ErrorTracker
from xrayradar.integrations.logging import setup_logging

# Initialize error tracker
tracker = ErrorTracker(dsn="https://xrayradar.com/your_project_id")

# Setup logging integration
# This will capture WARNING, ERROR, and CRITICAL log messages by default
setup_logging(client=tracker, level=logging.WARNING)

# Now all log messages at WARNING level and above will be sent to XrayRadar
logging.warning("This warning will be sent to XrayRadar")
logging.error("This error will be sent to XrayRadar")

# You can also exclude specific loggers
setup_logging(
    client=tracker,
    level=logging.ERROR,
    exclude_loggers={"urllib3", "requests"}  # Exclude noisy loggers
)
```

## Advanced Usage

### Custom Context

```python
from xrayradar import ErrorTracker

tracker = ErrorTracker(dsn="https://xrayradar.com/your_project_id")

# Set user context
tracker.set_user(
    id="123",
    email="user@example.com",
    username="johndoe"
)

# Add tags
tracker.set_tag("feature", "checkout")
tracker.set_tag("locale", "en-US")

# Add extra context
tracker.set_extra("cart_value", 99.99)
tracker.set_extra("payment_method", "credit_card")

# Add breadcrumbs
tracker.add_breadcrumb(
    message="User clicked checkout button",
    category="user",
    level="info"
)

# Capture exception with additional context
try:
    process_payment()
except Exception as e:
    tracker.capture_exception(e, payment_stage="processing")
```

### Breadcrumbs

Breadcrumbs capture a trail of events leading up to an error, providing crucial debugging context. The SDK supports both automatic and manual breadcrumb capture.

#### Automatic Breadcrumbs (Framework Middleware)

When using the framework integrations (Django, FastAPI, Flask), HTTP request breadcrumbs are **automatically captured**:

- Each incoming HTTP request is recorded as a breadcrumb
- Each request starts with an empty breadcrumb list in its own scope, so concurrent requests don't mix
- Request details include: method, URL, path, and query string

```python
# Django - automatic after adding middleware
MIDDLEWARE = ['xrayradar.integrations.django.ErrorTrackerMiddleware', ...]

# FastAPI
FastAPIIntegration(app, tracker)

# Flask
FlaskIntegration(app, tracker)
```

#### Automatic Console Breadcrumbs (Logging)

Python logging can be captured as **console** breadcrumbs so log messages appear in the timeline when an error is later captured (no separate events per log line):

```python
import logging
from xrayradar import ErrorTracker
from xrayradar.integrations.logging import setup_logging

tracker = ErrorTracker(dsn="https://xrayradar.com/your_project_id")
setup_logging(client=tracker, level=logging.INFO, capture_as_breadcrumbs=True)

# These become breadcrumbs (type=console), visible in the event timeline on error
logging.info("User opened settings")
logging.debug("Cache hit for key x")
# ... later, if an exception occurs, all of these appear as breadcrumbs
```

Use `capture_as_breadcrumbs=False` (default) to send log records as **events** instead of breadcrumbs.

#### User Actions / Clicks (Manual)

The Python SDK runs server-side, so it cannot observe DOM clicks directly. Record user actions by adding breadcrumbs when your backend handles the corresponding request:

```python
# When your API receives a request that represents a user click or action:
tracker.add_breadcrumb(
    message="User clicked Submit",
    type="ui",
    category="user.action",
    data={"button_id": "submit", "form": "checkout"}
)
```

Use `type="ui"` for user interactions and `type="navigation"` for page/route changes. Real-time DOM/console capture in the browser would require a JavaScript SDK.

#### Manual Breadcrumbs

Add custom breadcrumbs to track specific events:

```python
from xrayradar import ErrorTracker

tracker = ErrorTracker(dsn="https://xrayradar.com/your_project_id")

# Basic breadcrumb
tracker.add_breadcrumb(message="User clicked checkout")

# Full breadcrumb with all options
tracker.add_breadcrumb(
    message="Payment processed",
    category="payment",      # Category for filtering
    level="info",            # debug, info, warning, error
    type="default",          # default, http, navigation, ui, console, error, query, user
    data={                   # Additional structured data
        "amount": 99.99,
        "currency": "USD",
        "method": "credit_card"
    }
)

# Example: track user journey
tracker.add_breadcrumb(message="Viewed product page", category="navigation")
tracker.add_breadcrumb(message="Added item to cart", category="cart")
tracker.add_breadcrumb(message="Started checkout", category="checkout")

# When exception occurs, all breadcrumbs are attached
try:
    process_payment()
except Exception as e:
    tracker.capture_exception(e)  # Includes all breadcrumbs above
```

#### Breadcrumb Configuration

```python
tracker = ErrorTracker(
    dsn="https://xrayradar.com/your_project_id",
    max_breadcrumbs=100  # Default: 100, max breadcrumbs to retain
)

# Clear breadcrumbs manually if needed
tracker.clear_breadcrumbs()
```

#### Breadcrumb Fields

| Field | Type | Description |
|-------|------|-------------|
| `message` | str | Description of the event |
| `category` | str | Category for filtering (e.g., "http", "ui", "navigation") |
| `level` | str | Severity: "debug", "info", "warning", "error" |
| `type` | str | Kind of breadcrumb: "default", "http", "navigation", "ui", "console", "error", "query", "user" |
| `data` | dict | Additional structured data |
| `timestamp` | datetime | When the event occurred (auto-set if not provided) |

### Before Send Callback

```python
from xrayradar import ErrorTracker, Event

def before_send(event: Event) -> Event:
    # Filter out certain errors
    if "404" in event.message:
        return None  # Don't send 404 errors
    
    # Modify event data
    event.contexts.tags["processed_by"] = "before_send"
    
    return event

tracker = ErrorTracker(
    dsn="https://xrayradar.com/your_project_id",
    before_send=before_send
)
```

### Configuration File

Create a configuration file (`xrayradar.json`):

```json
{
    "dsn": "https://xrayradar.com/your_project_id",
    "environment": "production",
    "release": "1.0.0",
    "sample_rate": 0.5,
    "max_breadcrumbs": 50,
    "timeout": 5.0,
    "verify_ssl": true,
    "auth_token": "your_token_here"
}
```

Load it in your code:

```python
from xrayradar.config import load_config
from xrayradar import ErrorTracker

config = load_config("xrayradar.json")
tracker = ErrorTracker(**config.to_dict())
```

## API Reference

### ErrorTracker

Main client class for error tracking.

#### Parameters

- `dsn` (str, optional): Data Source Name for connecting to the server
- `debug` (bool, default=False): Enable debug mode (prints to console)
- `environment` (str, default="development"): Environment name
- `release` (str, optional): Release version
- `server_name` (str, optional): Server name
- `sample_rate` (float, default=1.0): Sampling rate (0.0 to 1.0)
- `max_breadcrumbs` (int, default=100): Maximum number of breadcrumbs
- `before_send` (callable, optional): Callback to modify or drop (return `None`) events before sending. Each event has its own copy of the context, so changes don't affect later events
- `transport` (Transport, optional): Custom transport implementation, used as-is (it is not wrapped in the background queue)
- `auto_enabling_integrations` (bool, default=True): With a DSN, install a `sys.excepthook` that reports uncaught exceptions
- `send_default_pii` (bool, default=False): Send IP addresses, query strings, auth headers, request bodies and unscrubbed database error text. Also read from `XRAYRADAR_SEND_DEFAULT_PII`
- `queue_size` (int, default=100): Max events buffered for the background sender

Passed through to `HttpTransport` (DSN only):

- `auth_token` (str, optional): Sent as `X-Xrayradar-Token`; falls back to `XRAYRADAR_AUTH_TOKEN`
- `timeout` (float, default=5.0): HTTP timeout per event, in seconds
- `verify_ssl` (bool, default=True): Verify TLS certificates
- `max_payload_size` (int, default=102400): Payloads above this size (bytes) are truncated

#### Methods

- `capture_exception(exception=None, level=Level.ERROR, message=None, **extra_context)`: Capture an exception. `level` can be a `Level` or a string such as `"warning"`. A `tags={...}` keyword is merged into the event's tags; any other keyword goes into `extra` for this event only
- `capture_message(message, level=Level.ERROR, **extra_context)`: Capture a message (same `level` and keyword rules)
- `add_breadcrumb(message, category=None, level=None, data=None, timestamp=None, type=None)`: Add a breadcrumb
- `set_user(**user_data)`: Set user context
- `set_tag(key, value)`: Set a tag
- `set_extra(key, value)`: Set extra context data
- `set_context(context_type, context_data)`: Set context data
- `clear_breadcrumbs()`: Clear the breadcrumbs of the current scope (or the global ones)
- `new_scope()`: Context manager that isolates user/request/tags/extra/breadcrumbs for a block of work
- `push_scope()` / `pop_scope(token)`: Lower-level version of `new_scope()` for frameworks with separate start/end hooks
- `flush(timeout=None)`: Wait for queued events to be sent; returns `False` on timeout
- `close(timeout=2.0)`: Flush (bounded by `timeout`) and release resources

### Global Functions

- `init(**kwargs)`: Initialize the global error tracker client
- `get_client()`: Get the global error tracker client
- `capture_exception(*args, **kwargs)`: Capture an exception using the global client
- `capture_message(message, *args, **kwargs)`: Capture a message using the global client
- `add_breadcrumb(*args, **kwargs)`: Add a breadcrumb using the global client
- `set_user(**user_data)`: Set user context using the global client
- `set_tag(key, value)`: Set a tag using the global client
- `set_extra(key, value)`: Set extra context data using the global client

## Data Models

### Event

Represents an error tracking event with the following fields:

- `event_id`: Unique identifier for the event
- `timestamp`: Event timestamp
- `level`: Error level (fatal, error, warning, info, debug)
- `message`: Event message
- `platform`: Platform (always "python")
- `sdk`: SDK information
- `contexts`: Event context (user, request, tags, extra)
- `exception`: Exception information (if applicable)
- `breadcrumbs`: List of breadcrumbs
- `fingerprint`: Event fingerprint for grouping
- `modules`: Loaded Python modules

### Context

Contains context information:

- `user`: User information
- `request`: HTTP request information
- `tags`: Key-value tags
- `extra`: Additional context data
- `server_name`: Server name
- `release`: Release version
- `environment`: Environment name

## Transport Layer

The SDK supports multiple transport implementations:

- `HttpTransport`: Sends events via HTTP to a server (synchronously)
- `BackgroundTransport`: Wraps another transport and sends from a worker thread with a bounded queue. This is the default when a DSN is set
- `DebugTransport`: Prints events to console (for development)
- `NullTransport`: Discards all events (for testing)

## Development

### Setup

```bash
# Clone the repository
git clone https://github.com/KingPegasus/XrayRadar-Python-SDK.git
cd xrayradar

# Install in development mode
pip install -e .[dev]

# Run tests
pytest

# Run linting
flake8 src/
black src/

# Type checking
mypy src/
```

### Testing

```bash
# Run all tests
pytest

# Run with coverage
pytest --cov=xrayradar --cov-report=html

# View coverage report
# Open htmlcov/index.html in your browser

# Run specific test file
pytest tests/test_client.py
```

> **Note**: Test coverage reports are automatically generated in CI and deployed to [GitHub Pages](https://kingpegasus.github.io/XrayRadar-Python-SDK/). To enable this:
> 1. Go to your repository **Settings** → **Pages**
> 2. Under **Source**, select **GitHub Actions**
> 3. Save the settings
> 4. After the next push to `main`, the coverage report will be available at the GitHub Pages URL

## Changelog

See [CHANGELOG.md](CHANGELOG.md) for a detailed history of changes and version releases.

## Security

For security practices, audit results, and reporting security issues, see [SECURITY.md](SECURITY.md).

## License

MIT License - see LICENSE file for details.

## Contributing

1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Add tests for new functionality
5. Run the test suite
6. Submit a pull request

## Support

For bug reports and feature requests, please use the GitHub issue tracker.

---

XrayRadar is built and maintained by [Rhyme Solutions](https://rhymesolutions.com).
