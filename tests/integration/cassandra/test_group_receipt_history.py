from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_group_history_computes_delivery_status_without_per_message_reads(
    cassandra_session, monkeypatch
):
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
    messages = path + "/messages"

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(group)},
            json={"title": "Statuses", "initialMemberIds": [str(first), str(second)]},
        )
        assert created.status_code == 200, created.text
        message_ids = []
        for sender in (owner, owner, second, owner):
            actor = sender
            sent = await client.post(
                messages, json={"clientMessageId": str(uuid7()), "text": "Stored"}
            )
            assert sent.status_code == 200, sent.text
            message_ids.append(sent.json()["message"]["messageId"])
        actor = first
        ack = await client.post(
            path + "/receipts",
            json={"kind": "READ", "throughMessageId": message_ids[0]},
        )
        assert ack.status_code == 200, ack.text
        actor = second
        ack = await client.post(
            path + "/receipts",
            json={"kind": "DELIVERED", "throughMessageId": message_ids[1]},
        )
        assert ack.status_code == 200, ack.text

        calls = 0
        execute = cassandra_session.execute_async

        def count_requests(*args, **kwargs):
            nonlocal calls
            calls += 1
            return execute(*args, **kwargs)

        actor = owner
        view = {"receiptView": "watermarks-v1"}
        with monkeypatch.context() as probe:
            probe.setattr(cassandra_session, "execute_async", count_requests)
            one = await client.get(messages, params={**view, "limit": 1})
            one_page_calls = calls
            calls = 0
            page = await client.get(messages, params=view)
            assert 0 < calls <= one_page_calls
        assert one.status_code == page.status_code == 200
        assert [item["deliveryStatus"] for item in page.json()["items"]] == [
            "READ",
            "DELIVERED",
            "SENT",
            "SENT",
        ]

        legacy = await client.get(messages)
        assert legacy.status_code == 200, legacy.text
        assert all("deliveryStatus" not in item for item in legacy.json()["items"])
