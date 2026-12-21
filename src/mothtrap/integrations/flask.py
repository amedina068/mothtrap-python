"""The Flask integration.

    from flask import Flask
    import mothtrap
    from mothtrap.integrations.flask import init_app

    mothtrap.init(environment="production")
    app = Flask(__name__)
    init_app(app)

``init_app()`` wraps ``app.wsgi_app`` with the WSGI middleware, so each
request gets its own scope and its request data. It listens to the signal
``got_request_exception``, because Flask catches the exceptions of the views
and answers 500. The event gets the URL rule as the transaction, for example
``GET /orders/<int:order_id>``.
"""

from __future__ import annotations

from typing import Any

from mothtrap.integrations.wsgi import MothtrapWSGIMiddleware
from mothtrap.scope import writable_scope

FLASK_MECHANISM = {"type": "flask", "handled": False}


def _client() -> Any:
    from mothtrap.api import get_client

    return get_client()


def init_app(app: Any) -> Any:
    """Connects the SDK to a Flask app. Returns the app."""
    from flask import got_request_exception

    if getattr(app, "_mothtrap_installed", False):
        return app
    app.wsgi_app = MothtrapWSGIMiddleware(app.wsgi_app)
    got_request_exception.connect(_on_exception, app, weak=False)
    app.before_request(_before_request)
    app._mothtrap_installed = True
    client = _client()
    if client is not None:
        client.add_integration("flask")
    return app


def _before_request() -> None:
    try:
        from flask import request

        rule = request.url_rule
        if rule is not None:
            writable_scope().set_transaction(f"{request.method} {rule.rule}")
    except Exception:
        pass


def _on_exception(sender: Any, exception: BaseException, **extra: Any) -> None:
    client = _client()
    if client is not None:
        client.capture_exception(exception, mechanism=FLASK_MECHANISM)
