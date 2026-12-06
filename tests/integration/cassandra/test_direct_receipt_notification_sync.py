from datetime import timedelta
from uuid import uuid7

import httpx2
import pytest
from cassandra import OperationTimedOut

from app.domain.clock import utc_now
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_reordered_direct_outbox_notifications_resolve_full_sync_snapshot(
    cassandra_session, monkeypatch
):
    author, reader = uuid7(), uuid7()
    actor = author

    class Identity:
        async def require_registered(self, user_id):
            assert user_id in (author, reader)

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"d" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor

    async def claim_receipts():
        now = utc_now()
        batch = await runtime.messages.outbox.claim_batch(
            owner_token=uuid7(),
            claimed_at=now,
            claim_expires_at=now + timedelta(minutes=1),
            limit=20,
        )
        return [
            event for event in batch if event.type == "receipt.watermark_advanced.v1"
        ]

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        root = "/api/v1/dialogues"
        created = await client.post(root + "/direct", json={"peerId": str(reader)})
        assert created.status_code == 201, created.text
        path = root + "/" + created.json()["dialog"]["dialogId"]
        message_ids = []
        for message_text in ("First", "Second"):
            sent = await client.post(
                path + "/messages",
                json={"clientMessageId": str(uuid7()), "text": message_text},
            )
            assert sent.status_code == 200, sent.text
            message_ids.append(sent.json()["message"]["messageId"])

        sync_params = {"receiptView": "watermarks-v1"}
        before = await client.get(root + "/sync", params=sync_params)
        assert before.status_code == 200, before.text
        sync_params["cursor"] = before.json()["cursor"]
        actor = reader
        delivery = await client.post(
            path + "/receipts",
            json={"kind": "DELIVERED", "throughMessageId": message_ids[1]},
        )
        assert delivery.status_code == 200, delivery.text

        execute = cassandra_session.execute_async

        def pause_sync(query, *args, **kwargs):
            if "INSERT INTO user_sync" in str(query):
                raise OperationTimedOut()
            return execute(query, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(cassandra_session, "execute_async", pause_sync)
            read = await client.post(
                path + "/receipts",
                json={"kind": "READ", "throughMessageId": message_ids[0]},
            )
            assert read.status_code == 503, read.text
        [older] = await claim_receipts()
        assert older.payload["payload"]["statusVersion"] == 2

        assert await runtime.messages.repair_pending() == 1
        [newer] = await claim_receipts()
        assert newer.payload["payload"]["statusVersion"] == 3

        actor = author
        snapshots = {}
        for notice in (newer, older):
            while str(notice.id) not in snapshots:
                response = await client.get(
                    root + "/sync", params={**sync_params, "limit": 1}
                )
                assert response.status_code == 200, response.text
                page = response.json()
                sync_params["cursor"] = page["cursor"]
                snapshots.update(
                    {item["eventId"]: item["receipt"] for item in page["items"]}
                )
                assert page["hasMore"] or str(notice.id) in snapshots
        latest = max(snapshots.values(), key=lambda item: item["statusVersion"])
        assert latest["deliveredThrough"] == {
            "messageId": message_ids[1],
            "position": 2,
        }
        assert latest["readThrough"] == {"messageId": message_ids[0], "position": 1}
        assert latest["readerId"] == str(reader)
