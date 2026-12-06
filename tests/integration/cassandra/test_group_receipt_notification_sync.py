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
async def test_group_receipt_notifications_wait_for_each_authors_sync(
    cassandra_session, monkeypatch
) -> None:
    owner, author, reader, group = (uuid7() for _ in range(4))
    actor = owner

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) <= {owner, author, reader}

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"r" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor

    async def claim_receipts():
        now = utc_now()
        batch = await runtime.messages.outbox.claim_batch(
            owner_token=uuid7(),
            claimed_at=now,
            claim_expires_at=now + timedelta(minutes=1),
            limit=30,
        )
        return [
            event for event in batch if event.type == "receipt.watermark_advanced.v2"
        ]

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        root = "/api/v1/dialogues"
        path = f"{root}/{group}"
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(group)},
            json={
                "title": "Shared read",
                "initialMemberIds": [str(author), str(reader)],
            },
        )
        assert created.status_code == 200, created.text
        for sender in (owner, author):
            actor = sender
            sent = await client.post(
                path + "/messages",
                json={"clientMessageId": str(uuid7()), "text": "Incoming message"},
            )
            assert sent.status_code == 200, sent.text
        through = sent.json()["message"]["messageId"]

        view = {"view": "groups-v1", "receiptView": "watermarks-v1"}
        cursors = {}
        for actor in (owner, author):
            sync = await client.get(root + "/sync", params=view)
            assert sync.status_code == 200, sync.text
            cursors[actor] = sync.json()["cursor"]

        execute = cassandra_session.execute_async

        def unavailable_sync_write(query, *args, **kwargs):
            if "INSERT INTO user_sync" in str(query):
                raise OperationTimedOut()
            return execute(query, *args, **kwargs)

        actor = reader
        with monkeypatch.context() as fault:
            fault.setattr(cassandra_session, "execute_async", unavailable_sync_write)
            read = await client.post(
                path + "/receipts",
                json={"kind": "READ", "throughMessageId": through},
            )
        assert read.status_code == 503, read.text
        assert await claim_receipts() == []

        await runtime.messages.repair_pending()
        events = {event.key: str(event.id) for event in await claim_receipts()}
        assert set(events) == {str(owner), str(author)}
        for actor in (owner, author):
            sync = await client.get(
                root + "/sync", params={**view, "cursor": cursors[actor]}
            )
            assert sync.status_code == 200, sync.text
            [notice] = sync.json()["items"]
            assert notice["eventId"] == events[str(actor)]
            assert notice["receipt"]["readerId"] == str(reader)
            assert notice["receipt"]["readThrough"] == {
                "messageId": through,
                "position": 2,
            }
