from uuid import uuid7

import httpx2
import pytest

from app.application.exceptions.dependencies import StorageUnavailableError
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_direct_own_ack_is_forbidden_while_previous_receipt_outbox_is_unavailable(
    cassandra_session, monkeypatch
):
    author, reader = uuid7(), uuid7()
    actor = author

    class Identity:
        async def require_registered(self, user_id):
            assert user_id in (author, reader)

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"a" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor

    async def unavailable(events):
        assert len(events) == 1
        raise StorageUnavailableError("Recovery queue is full")

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        root = "/api/v1/dialogues"
        created = await client.post(root + "/direct", json={"peerId": str(reader)})
        assert created.status_code == 201, created.text
        path = root + "/" + created.json()["dialog"]["dialogId"]
        message_ids = []
        for sender in (author, reader):
            actor = sender
            sent = await client.post(
                path + "/messages",
                json={"clientMessageId": str(uuid7()), "text": "Stored"},
            )
            assert sent.status_code == 200, sent.text
            message_ids.append(sent.json()["message"]["messageId"])

        receipts = path + "/receipts"
        incoming = {"kind": "READ", "throughMessageId": message_ids[0]}
        own = {"kind": "READ", "throughMessageId": message_ids[1]}
        with monkeypatch.context() as fault:
            fault.setattr(runtime.messages.outbox, "save_messages", unavailable)
            interrupted = await client.post(receipts, json=incoming)
            assert interrupted.status_code == 503, interrupted.text
            forbidden = await client.post(receipts, json=own)
            assert forbidden.status_code == 403, forbidden.text
            assert forbidden.json()["code"] == "receipt_requires_incoming_message"
            repeated = await client.post(receipts, json=incoming)
            assert repeated.status_code == 503, repeated.text

        repaired = await client.post(receipts, json=incoming)
        assert repaired.status_code == 200, repaired.text
        assert repaired.json()["changed"] is False
        assert repaired.json()["watermark"]["statusVersion"] == 2
