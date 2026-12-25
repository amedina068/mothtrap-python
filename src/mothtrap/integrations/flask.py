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

If the app gives no user, the event gets the id of the user of Flask-Login. The SDK reads
only a user that Flask-Login loaded before, and it starts no database query.
"""

from __future__ import annotations

from typing import Any

from mothtrap import _logger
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
        from flask import g, request

        _add_user(g._get_current_object())
        rule = request.url_rule
        if rule is not None:
            transaction = f"{request.method} {rule.rule}"
            writable_scope().set_transaction_factory(lambda: transaction)
    except Exception:
        pass


def _add_user(data: Any) -> None:
    """Adds the user of Flask-Login to the request data that the SDK reads at capture time.

    ``data`` is the ``flask.g`` of this request, so an event never gets the user of another
    request.
    """
    scope = writable_scope()
    read = scope.request_factory
    if read is None:
        return

    def build() -> Any:
        info = read()
        if info is not None:
            info.user = _user(data)
        return info

    scope.set_request_factory(build)


def _user(data: Any) -> dict[str, Any] | None:
    """The plain fields of the loaded user. A property of its class can start a query."""
    try:
        fields = vars(data.get("_login_user"))
    except _logger.time_limits:
        raise
    except Exception:
        return None  # No user, or an object with no fields of its own.
    names = ("id", "email", "username", "name")
    found = {name: fields[name] for name in names if fields.get(name) is not None}
    if "id" not in found:
        key = _sqlalchemy_id(fields.get("_sa_instance_state"))
        if key is not None:
            found["id"] = key
        elif fields:
            _tell_no_id()
    return found


def _sqlalchemy_id(state: Any) -> Any:
    """The id of a SQLAlchemy object that a commit expired. No query starts.

    SQLAlchemy keeps the primary key of the row next to the object. It is the id only when the
    attribute ``id`` has the one column of the primary key.
    """
    if state is None:
        return None
    try:
        _, values, *_ = state.key
        (column,) = state.mapper.primary_key
        if state.mapper.get_property_by_column(column).key != "id":
            return None
        (value,) = values
        return value
    except _logger.time_limits:
        raise
    except Exception:
        return None  # The object is not in the database, or its key has two columns.


def _tell_no_id() -> None:
    client = _client()
    if client is not None and not getattr(client, "_told_no_id", False):
        client._told_no_id = True
        client.logger.debug(
            "The user of Flask-Login has no plain id. Call set_user() with the id in the request."
        )


def _on_exception(sender: Any, exception: BaseException, **extra: Any) -> None:
    client = _client()
    if client is not None:
        client.capture_exception(exception, mechanism=FLASK_MECHANISM)
