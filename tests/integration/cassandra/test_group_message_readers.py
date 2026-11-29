from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_readers_are_paginated_and_retained_after_removal(cassandra_session):
    owner, first, second, group = (uuid7() for _ in range(4))
    actor = owner

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, first, second}

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"r" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    root = "/api/v1/dialogues"
    path = f"{root}/{group}"

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(group)},
            json={"title": "Readers", "initialMemberIds": [str(first), str(second)]},
        )
        assert created.status_code == 200, created.text
        sent = await client.post(
            path + "/messages",
            json={"clientMessageId": str(uuid7()), "text": "Who has read this?"},
        )
        assert sent.status_code == 200, sent.text
        message_id = sent.json()["message"]["messageId"]
        readers = f"{path}/messages/{message_id}/readers"
        body = {"kind": "READ", "throughMessageId": message_id}
        for member in (first, second):
            actor = member
            ack = await client.post(path + "/receipts", json=body)
            assert ack.status_code == 200, ack.text

        actor = first
        old_page = await client.get(readers, params={"limit": 1})
        assert old_page.status_code == 200, old_page.text
        old_cursor = old_page.json()["nextCursor"]

        actor = owner
        removed = await client.delete(
            path + f"/members/{first}", headers={"Idempotency-Key": str(uuid7())}
        )
        assert removed.status_code == 204, removed.text
        first_page = await client.get(readers, params={"limit": 1})
        assert first_page.status_code == 200, first_page.text
        first_items = first_page.json()["items"]
        assert len(first_items) == 1
        cursor = first_page.json()["nextCursor"]
        assert cursor
        second_page = await client.get(readers, params={"limit": 1, "cursor": cursor})
        assert second_page.status_code == 200, second_page.text
        assert second_page.json()["nextCursor"] is None
        assert first_items + second_page.json()["items"] == [
            {"readerId": str(member), "statusVersion": 2}
            for member in sorted((first, second))
        ]

        actor = second
        foreign = await client.get(readers, params={"cursor": cursor})
        assert foreign.status_code == 400
        assert foreign.json()["code"] == "invalid_cursor"
        actor = first
        access = await client.get(readers, params={"cursor": old_cursor})
        replay = await client.post(path + "/receipts", json=body)
        assert access.status_code == replay.status_code == 404
        assert access.json()["code"] == replay.json()["code"] == "not_found"
