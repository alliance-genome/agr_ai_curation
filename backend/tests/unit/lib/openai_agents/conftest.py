import logging

import pytest


@pytest.fixture
def sentry_error_events(request):
    """Collect events with the production redaction hook and selected log promotion."""
    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration
    from sentry_sdk.transport import Transport
    from src.lib.observability.sentry import before_send

    events = []

    class MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            events.extend(item.get_event() for item in envelope.items if item.headers["type"] == "event")

    with sentry_sdk.Client(
        dsn="http://public@example.invalid/1", transport=MemoryTransport, before_send=before_send,
        default_integrations=False,
        integrations=[LoggingIntegration(event_level=getattr(request, "param", logging.ERROR))],
    ) as client, sentry_sdk.isolation_scope() as scope:
        scope.set_client(client)
        yield events
