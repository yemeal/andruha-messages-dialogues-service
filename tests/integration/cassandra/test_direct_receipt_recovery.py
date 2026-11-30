from datetime import timedelta
from uuid import uuid7

import httpx2
import pytest

from app.domain.clock import utc_now
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_direct_ack_recovers_one_outbox_event_after_losing_the_write_response(
    cassandra_session, lost_commit_response, monkeypatch
):
    author, reader = uuid7(), uuid7()
    actor = author

    class Identity:
        async def require_registered(self, user_id):
            assert user_id in (author, reader)

    def start():
        runtime = MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"r" * 32)
        )
        app = create_app(runtime=runtime)
        app.dependency_overrides[get_actor] = lambda: actor
        return runtime, httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        )

    _, client = start()
    async with client:
        created = await client.post(
            "/api/v1/dialogues/direct", json={"peerId": str(reader)}
        )
        assert created.status_code == 201, created.text
        dialog_id = created.json()["dialog"]["dialogId"]
        path = f"/api/v1/dialogues/{dialog_id}"
        sent = await client.post(
            path + "/messages",
            json={"clientMessageId": str(uuid7()), "text": "Deliver once"},
        )
        assert sent.status_code == 200, sent.text
        message = sent.json()["message"]
        body = {"kind": "DELIVERED", "throughMessageId": message["messageId"]}

        execute = cassandra_session.execute_async

        def interrupt_outbox_write(query, *args, **kwargs):
            response = execute(query, *args, **kwargs)
            if "INSERT INTO message_outbox" in str(query):
                return lost_commit_response(response)
            return response

        actor = reader
        with monkeypatch.context() as fault:
            fault.setattr(cassandra_session, "execute_async", interrupt_outbox_write)
            interrupted = await client.post(path + "/receipts", json=body)
        assert interrupted.status_code == 503, interrupted.text

    restarted, client = start()
    assert await restarted.messages.repair_pending() == 1
    assert await restarted.messages.repair_pending() == 0
    async with client:
        repeated = await client.post(path + "/receipts", json=body)
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["changed"] is False
    watermark = repeated.json()["watermark"]
    assert watermark["readThrough"] is None

    now = utc_now()
    claimed = await restarted.messages.outbox.claim_batch(
        owner_token=uuid7(),
        claimed_at=now,
        claim_expires_at=now + timedelta(minutes=1),
        limit=20,
    )
    [event] = [item for item in claimed if item.type == "receipt.watermark_advanced.v1"]
    assert event.key == str(author)
    assert event.payload["payload"] == {
        "targetUserId": str(author),
        "dialogId": dialog_id,
        "kind": "DELIVERED",
        "throughMessageId": message["messageId"],
        "throughMessageTime": message["sentAt"],
        "statusVersion": watermark["statusVersion"],
    }
