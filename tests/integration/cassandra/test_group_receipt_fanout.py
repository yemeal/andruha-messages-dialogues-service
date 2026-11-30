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
async def test_read_of_old_group_history_reaches_each_covered_author(cassandra_session):
    owner, author, reader, observer, group = (uuid7() for _ in range(5))
    actor = owner

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) <= {owner, author, reader, observer}

        async def require_registered(self, user_id):
            assert user_id == reader

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"r" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    root = "/api/v1/dialogues"
    path = f"{root}/{group}"
    view = {"view": "groups-v1", "receiptView": "watermarks-v1"}
    event_type = "receipt.watermark_advanced.v2"

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(group)},
            json={
                "title": "Group receipts",
                "initialMemberIds": [str(author), str(observer)],
            },
        )
        assert created.status_code == 200, created.text
        for sender in (owner, author):
            actor = sender
            sent = await client.post(
                path + "/messages",
                json={"clientMessageId": str(uuid7()), "text": "Before joining"},
            )
            assert sent.status_code == 200, sent.text
        through = sent.json()["message"]["messageId"]
        actor = owner
        added = await client.post(
            path + "/members",
            headers={"Idempotency-Key": str(uuid7())},
            json={"userId": str(reader)},
        )
        assert added.status_code == 200, added.text

        actor = reader
        body = {"kind": "READ", "throughMessageId": through}
        checked = await client.post(path + "/receipts", json=body)
        assert checked.status_code == 200, checked.text
        watermark = checked.json()["watermark"]
        assert watermark["readerId"] == str(reader)
        assert watermark["statusVersion"] == 2
        assert watermark["readThrough"] == {"messageId": through, "position": 2}
        assert watermark["deliveredThrough"] == watermark["readThrough"]
        repeated = await client.post(path + "/receipts", json=body)
        assert repeated.status_code == 200, repeated.text
        assert repeated.json() == {"changed": False, "watermark": watermark}

        sync_ids = {}
        for actor in (owner, author, observer, reader):
            sync = await client.get(root + "/sync", params=view)
            assert sync.status_code == 200, sync.text
            items = [
                item for item in sync.json()["items"] if item["type"] == event_type
            ]
            if actor in (owner, author):
                (item,) = items
                assert item["receipt"] == watermark
                sync_ids[str(actor)] = item["eventId"]
            else:
                assert items == []

    now = utc_now()
    outbox = await runtime.messages.outbox.claim_batch(
        owner_token=uuid7(),
        claimed_at=now,
        claim_expires_at=now + timedelta(minutes=1),
        limit=30,
    )
    events = [item for item in outbox if item.type == event_type]
    assert len(events) == 2
    assert {item.key: str(item.id) for item in events} == sync_ids
    for item in events:
        assert item.payload["payload"] == {
            "targetUserId": item.key,
            "dialogId": str(group),
            "readerId": str(reader),
            "statusVersion": watermark["statusVersion"],
            "deliveredThrough": watermark["deliveredThrough"],
            "readThrough": watermark["readThrough"],
        }
