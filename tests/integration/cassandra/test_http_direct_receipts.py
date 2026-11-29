from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_direct_read_ack_advances_both_checkpoints_and_replays_as_noop(
    cassandra_session,
):
    author, reader = uuid7(), uuid7()
    actor = author

    class Identity:
        async def require_registered(self, user_id):
            assert user_id in (author, reader)

    app = create_app(
        runtime=MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"r" * 32)
        )
    )
    app.dependency_overrides[get_actor] = lambda: actor
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            "/api/v1/dialogues/direct", json={"peerId": str(reader)}
        )
        assert created.status_code == 201, created.text
        dialog_id = created.json()["dialog"]["dialogId"]
        path = f"/api/v1/dialogues/{dialog_id}"
        sent = await client.post(
            path + "/messages",
            json={"clientMessageId": str(uuid7()), "text": "Read up to here"},
        )
        assert sent.status_code == 200, sent.text
        message_id = sent.json()["message"]["messageId"]

        actor = reader
        body = {"kind": "READ", "throughMessageId": message_id}
        acknowledged = await client.post(path + "/receipts", json=body)
        assert acknowledged.status_code == 200, acknowledged.text
        acknowledgment = acknowledged.json()
        assert acknowledgment["changed"] is True
        watermark = acknowledgment["watermark"]
        assert watermark["readerId"] == str(reader)
        assert watermark["dialogId"] == dialog_id
        assert watermark["statusVersion"] == 2
        checkpoint = {"messageId": message_id, "position": 1}
        assert watermark["deliveredThrough"] == checkpoint
        assert watermark["readThrough"] == checkpoint

        repeated = await client.post(path + "/receipts", json=body)
        assert repeated.status_code == 200, repeated.text
        assert repeated.json() == {"watermark": watermark, "changed": False}
