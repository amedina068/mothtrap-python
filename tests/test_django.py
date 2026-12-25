"""Tests of the Django integration: the middleware, the app config and the signal."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from typing import Any, ClassVar

import pytest

pytest.importorskip("django")

import django
from django.conf import settings
from django.core.exceptions import BadRequest, PermissionDenied, SuspiciousOperation
from django.http import Http404, HttpRequest, HttpResponse
from django.urls import path
from django.utils.functional import SimpleLazyObject

import mothtrap
from mothtrap.integrations.django import MothtrapMiddleware, _user
from mothtrap.options import build_options

from .conftest import events, only_event


class FakeUser:
    is_authenticated = True
    pk = 7
    email = "ana@example.com"

    def get_username(self) -> str:
        return "ana"


def fake_auth(get_response: Callable[[HttpRequest], HttpResponse]) -> Callable[..., HttpResponse]:
    def middleware(request: HttpRequest) -> HttpResponse:
        request.user = FakeUser()
        return get_response(request)

    return middleware


def order_view(request: HttpRequest, order_id: int) -> HttpResponse:
    mothtrap.add_breadcrumb("in the view")
    raise RuntimeError(f"order {order_id} failed")


def user_view(request: HttpRequest, kind: str) -> HttpResponse:
    if kind == "record":
        mothtrap.set_user(request.user)
    elif kind == "removed":
        mothtrap.set_user(None)
    else:
        mothtrap.set_user({"id": 1, "email": "ana@example.com", "phone": "5215512345678"})
    raise RuntimeError(kind)


def ok_view(request: HttpRequest) -> HttpResponse:
    mothtrap.set_tag("leak", "yes")
    return HttpResponse("ok")


urlpatterns = [
    path("orders/<int:order_id>/", order_view),
    path("ok/", ok_view),
    path("user/<kind>/", user_view),
]

if not settings.configured:
    settings.configure(
        DEBUG=False,
        SECRET_KEY="tests-only",
        ALLOWED_HOSTS=["testserver"],
        ROOT_URLCONF=__name__,
        INSTALLED_APPS=["mothtrap.integrations.django"],
        MIDDLEWARE=[
            "mothtrap.integrations.django.MothtrapMiddleware",
            f"{__name__}.fake_auth",
        ],
        DATABASES={},
        LOGGING_CONFIG=None,
    )
    django.setup()


def client() -> Any:
    from django.test import Client

    return Client(raise_request_exception=False)


def test_a_view_error_has_the_route_the_user_and_the_request(
    memory: mothtrap.MemoryTransport,
) -> None:
    mothtrap.init(transport=memory, request_body="always", register_error_handlers=False)
    browser = client()
    assert browser.get("/ok/").status_code == 200
    response = browser.post(
        "/orders/9/?page=2",
        data='{"password": "hunter2", "name": "Ana"}',
        content_type="application/json",
        HTTP_AUTHORIZATION="Bearer secret",
    )
    assert response.status_code == 500
    event = only_event(memory)
    assert event["transaction"] == "POST /orders/<int:order_id>/"
    assert event["exceptions"][0]["mechanism"] == {"type": "django", "handled": False}
    assert event["user"] == {"id": "7", "ip_address": "127.0.0.1"}
    assert event["request"]["url"] == "http://testserver/orders/9/"
    assert event["request"]["query"] == {"page": "2"}
    assert event["request"]["body"] == {"password": "[Filtered]", "name": "Ana"}
    assert "Authorization" not in event["request"]["headers"]
    assert "tags" not in event
    assert [crumb["message"] for crumb in event["breadcrumbs"]] == ["in the view"]


def test_the_user_options_add_the_email(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(
        transport=memory,
        send_user_email=True,
        send_user_name=True,
        register_error_handlers=False,
    )
    client().get("/orders/1/")
    assert only_event(memory)["user"] == {
        "id": "7",
        "email": "ana@example.com",
        "username": "ana",
        "ip_address": "127.0.0.1",
    }


def test_the_app_decides_about_the_user(sdk: mothtrap.MemoryTransport) -> None:
    for kind in ("fields", "record", "removed"):
        client().get(f"/user/{kind}/")
    fields, record, removed = events(sdk)
    assert fields["user"] == {
        "id": "1",
        "email": "ana@example.com",
        "ip_address": "127.0.0.1",
        "data": {"phone": "5215512345678"},
    }
    assert record["user"] == {"id": "7", "ip_address": "127.0.0.1"}
    assert removed["user"] == {"ip_address": "127.0.0.1"}


def test_the_app_config_starts_the_sdk_from_the_settings(
    memory: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.apps import apps

    options = {"transport": memory, "register_error_handlers": False, "environment": "django-test"}
    monkeypatch.setattr(settings, "MOTHTRAP", options, raising=False)
    apps.get_app_config("mothtrap").ready()
    active = mothtrap.get_client()
    assert active is not None
    assert active.options.environment == "django-test"
    assert "django" in active.sdk()["integrations"]
    client().get("/orders/2/")
    assert len(events(memory)) == 1


def test_the_signal_captures_an_error_outside_the_middleware(
    memory: mothtrap.MemoryTransport,
) -> None:
    from mothtrap.integrations.django import on_request_exception

    mothtrap.init(transport=memory, register_error_handlers=False)
    try:
        raise ValueError("in another middleware")
    except ValueError:
        on_request_exception(sender=None, request=None)
    on_request_exception()
    assert events(memory)[0]["exceptions"][0]["mechanism"]["type"] == "django"


def test_the_helpers_survive_odd_requests() -> None:
    from mothtrap.integrations.django import _body, _transaction, _url, _user

    class Match:
        route = ""
        view_name = "orders:detail"

    class Broken:
        path = "/x"
        method = "GET"
        resolver_match: Match | None = None

        def build_absolute_uri(self, value: str) -> str:
            raise ValueError("DisallowedHost")

        @property
        def body(self) -> bytes:
            raise ValueError("RawPostDataException")

    request = Broken()
    meta = {"SERVER_NAME": "internal", "wsgi.url_scheme": "https"}
    assert _url(request, meta) == "https://internal/x"
    assert _body(request, 10) is None
    assert _user(request, build_options()) is None
    assert _transaction(request) is None
    request.resolver_match = Match()
    assert _transaction(request) == "GET orders:detail"


class LazyUser(FakeUser):
    """A user that counts the reads, as a database query does."""

    reads: ClassVar[list[str]] = []

    def get_deferred_fields(self) -> set[str]:
        return {"email"}


def test_the_sdk_never_loads_the_user() -> None:
    def load() -> LazyUser:
        LazyUser.reads.append("query")
        return LazyUser()

    LazyUser.reads.clear()
    options = build_options(send_user_email=True, send_user_name=True)
    request = HttpRequest()
    request.user = SimpleLazyObject(load)
    assert _user(request, options) is None
    assert LazyUser.reads == []
    # The view read the user, so the SDK can use it. The email is a deferred field.
    assert request.user.pk == 7
    assert _user(request, options) == {"id": "7", "username": "ana"}
    assert LazyUser.reads == ["query"]


@pytest.mark.parametrize(
    "problem", [Http404(), PermissionDenied(), SuspiciousOperation(), BadRequest()]
)
def test_a_client_error_is_not_an_event(
    memory: mothtrap.MemoryTransport, problem: Exception
) -> None:
    mothtrap.init(transport=memory, register_error_handlers=False)
    middleware = MothtrapMiddleware(lambda request: HttpResponse("ok"))
    middleware.process_exception(HttpRequest(), problem)
    assert events(memory) == []
    middleware.process_exception(HttpRequest(), ValueError("a real error"))
    assert len(events(memory)) == 1


def denied_view(request: HttpRequest) -> HttpResponse:
    raise PermissionDenied("no")


def suspicious_view(request: HttpRequest) -> HttpResponse:
    raise SuspiciousOperation("odd")


def host_view(request: HttpRequest) -> HttpResponse:
    return HttpResponse(request.get_host())


urlpatterns += [path("denied/", denied_view), path("suspicious/", suspicious_view)]
urlpatterns += [path("host/", host_view)]


def test_a_client_error_that_django_logs_is_not_an_event(memory: mothtrap.MemoryTransport) -> None:
    """Django logs these with ``exc_info``, on ``django.security`` at ERROR."""
    mothtrap.init(
        transport=memory, register_error_handlers=False, logging_event_level=logging.WARNING
    )
    browser = client()
    assert browser.get("/suspicious/").status_code == 400
    assert browser.get("/denied/").status_code == 403
    assert browser.get("/host/", HTTP_HOST="evil.example.com").status_code == 400
    assert [event for event in events(memory) if "exceptions" in event] == []
    # An error of the server is still one event.
    assert browser.get("/orders/9/").status_code == 500
    [event] = [event for event in events(memory) if "exceptions" in event]
    assert event["exceptions"][0]["type"] == "RuntimeError"


def test_the_app_can_still_send_a_client_error(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(
        transport=memory, register_error_handlers=False, logging_event_level=logging.ERROR
    )
    logging.getLogger("shop").error("denied", exc_info=PermissionDenied("log"))
    mothtrap.capture_exception(PermissionDenied("call"))
    found = [event["exceptions"][0]["message"] for event in events(memory)]
    assert found == ["log", "call"]


def test_the_sdk_does_no_query_for_a_query_set(memory: mothtrap.MemoryTransport) -> None:
    from django.db.models.query import QuerySet

    class Order:
        pass

    class Orders(QuerySet):  # type: ignore[misc]
        def __init__(self) -> None:
            self.model = Order

        def __iter__(self) -> Any:
            raise AssertionError("a query")

        __repr__ = __len__ = __iter__

    loads: list[str] = []

    def load() -> FakeUser:
        loads.append("query")
        return FakeUser()

    loaded = SimpleLazyObject(lambda: "Ana")
    assert str(loaded) == "Ana"
    mothtrap.init(transport=memory, include_frame_vars=True, register_error_handlers=False)
    orders, user = Orders(), SimpleLazyObject(load)
    mothtrap.set_extra("page", {"orders": orders, "user": user, "loaded": loaded})
    try:
        raise ValueError("one")
    except ValueError as error:
        mothtrap.capture_exception(error)
    event = only_event(memory)
    page = event["extra"]["page"]
    assert page["orders"].startswith("[Orders of ")
    assert page["orders"].endswith(".Order]")
    assert page["user"] == "[django.utils.functional.SimpleLazyObject]"
    assert page["loaded"] == "Ana"
    found = event["exceptions"][0]["frames"][0]["vars"]
    assert found["orders"] == page["orders"]
    assert loads == []


def test_a_model_is_its_class_and_its_key(memory: mothtrap.MemoryTransport) -> None:
    from django.db import models

    class Customer(models.Model):  # type: ignore[misc]
        email = models.TextField()

        class Meta:
            app_label = "shop"

        def __str__(self) -> str:
            raise AssertionError("The SDK read the model.")

    deferred = Customer.from_db("default", ["email"], ["ana@example.com"])
    assert "id" in deferred.get_deferred_fields()
    loaded = SimpleLazyObject(lambda: Customer(id=8))
    assert loaded.pk == 8
    mothtrap.init(transport=memory, include_frame_vars=True, register_error_handlers=False)
    customer = Customer(id=7, email="ana@example.com")
    mothtrap.set_extra(
        "shop",
        {"one": customer, "new": Customer(), "part": deferred, "lazy": loaded, customer: "key"},
    )
    try:
        raise ValueError("one")
    except ValueError as error:
        mothtrap.capture_exception(error)
    event = only_event(memory)
    name = event["extra"]["shop"]["new"].strip("[]")
    assert name.endswith("Customer")
    assert event["extra"]["shop"] == {
        "one": f"[{name} 7]",
        "new": f"[{name}]",
        "part": f"[{name}]",
        "lazy": f"[{name} 8]",
        f"[{name} 7]": "key",
    }
    assert event["exceptions"][0]["frames"][0]["vars"]["customer"] == f"[{name} 7]"


def test_a_lazy_user_as_the_id_starts_no_query(memory: mothtrap.MemoryTransport) -> None:
    def load() -> FakeUser:
        raise AssertionError("a query")

    mothtrap.init(transport=memory, register_error_handlers=False)
    mothtrap.set_user({"id": SimpleLazyObject(load)})
    mothtrap.capture_message("one")
    assert "user" not in only_event(memory)


def test_a_key_of_a_model_that_can_be_a_secret_is_never_sent(
    memory: mothtrap.MemoryTransport,
) -> None:
    from django.db import models

    class Invite(models.Model):  # type: ignore[misc]
        token = models.CharField(max_length=64, primary_key=True)

        class Meta:
            app_label = "shop"

    class Upload(models.Model):  # type: ignore[misc]
        id = models.UUIDField(primary_key=True)

        class Meta:
            app_label = "shop"

    key = uuid.UUID("0b9f3c1e-5d7a-4e2b-9c8d-a1f2e3d4c5b6")
    mothtrap.init(transport=memory, register_error_handlers=False)
    mothtrap.capture_message("%s and %s", params=[Invite(token="tok-secret"), Upload(id=key)])
    event = only_event(memory)
    assert "tok-secret" not in json.dumps(event["message"]["params"])
    invite, upload = event["message"]["params"]
    assert invite.endswith("Invite]")
    assert upload.endswith(f"Upload {key}]")
