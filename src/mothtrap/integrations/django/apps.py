"""The Django app config of the SDK."""

from __future__ import annotations

from typing import Any

from django.apps import AppConfig


class MothtrapConfig(AppConfig):  # type: ignore[misc]
    """Starts the SDK from ``settings.MOTHTRAP`` and listens to request exceptions."""

    name = "mothtrap.integrations.django"
    label = "mothtrap"
    verbose_name = "Mothtrap"

    def ready(self) -> None:
        from django.conf import settings
        from django.core.signals import got_request_exception

        import mothtrap
        from mothtrap.integrations.django import on_request_exception

        options: Any = getattr(settings, "MOTHTRAP", None)
        if isinstance(options, dict) and mothtrap.get_client() is None:
            mothtrap.init(**options)
        client = mothtrap.get_client()
        if client is not None:
            client.add_integration("django")
        got_request_exception.connect(
            on_request_exception, dispatch_uid="mothtrap.integrations.django"
        )
