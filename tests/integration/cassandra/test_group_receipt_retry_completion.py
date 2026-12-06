from uuid import uuid7

import httpx2
import pytest

from app.application.exceptions.dependencies import StorageUnavailableError
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_short_group_ack_retries_until_its_original_event_is_durable(
    cassandra_session, monkeypatch
):
    author, reader, group = (uuid7() for _ in range(3))
    actor = author

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {author, reader}

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"g" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    attempted = []

    async def unavailable(events):
        attempted.extend(event.id for event in events)
        if events:
            raise StorageUnavailableError("Recovery queue is full")

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        root = "/api/v1/dialogues"
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(group)},
            json={"title": "Retry ACK", "initialMemberIds": [str(reader)]},
        )
        assert created.status_code == 200, created.text
        path = f"{root}/{group}"
        sent = await client.post(
            path + "/messages",
            json={"clientMessageId": str(uuid7()), "text": "Stored"},
        )
        assert sent.status_code == 200, sent.text
        body = {"kind": "READ", "throughMessageId": sent.json()["message"]["messageId"]}
        actor = reader
        with monkeypatch.context() as fault:
            fault.setattr(runtime.messages.outbox, "save_messages", unavailable)
            first = await client.post(path + "/receipts", json=body)
            assert first.status_code == 503, first.text
            retry = await client.post(path + "/receipts", json=body)
            assert retry.status_code == 503, retry.text
        assert attempted and len(set(attempted)) == 1
        assert await runtime.messages.outbox.get(attempted[0]) is None

        repaired = await client.post(path + "/receipts", json=body)
        assert repaired.status_code == 200, repaired.text
        assert repaired.json()["changed"] is False
        assert repaired.json()["watermark"]["statusVersion"] == 2
        event = await runtime.messages.outbox.get(attempted[0])
        assert event is not None
        assert event.payload["payload"]["statusVersion"] == 2
