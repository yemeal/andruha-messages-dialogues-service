from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_row", [False, True], ids=["indexed", "legacy"])
async def test_group_ack_uses_author_projection_and_not_message_payloads(
    cassandra_session, monkeypatch, legacy_row
):
    author, second_author, reader, group = (uuid7() for _ in range(4))
    actor = author

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {author, second_author, reader}

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"i" * 32)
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
            json={
                "title": "Authors",
                "initialMemberIds": [str(second_author), str(reader)],
            },
        )
        assert created.status_code == 200, created.text
        message_ids = []
        for sender in (author, author, second_author):
            actor = sender
            sent = await client.post(
                path + "/messages",
                json={"clientMessageId": str(uuid7()), "text": "Stored"},
            )
            assert sent.status_code == 200, sent.text
            message_ids.append(sent.json()["message"]["messageId"])

        if legacy_row:
            await runtime.session.execute(
                "DELETE sender_id FROM message_history "
                "WHERE dialog_id=%s AND bucket=0 AND position=1",
                (group,),
            )
        calls = []
        execute = cassandra_session.execute_async

        def watch(query, *args, **kwargs):
            if "FROM message_history" in str(query):
                calls.append(str(query).partition(" FROM message_history")[0])
            return execute(query, *args, **kwargs)

        actor = reader
        with monkeypatch.context() as probe:
            probe.setattr(cassandra_session, "execute_async", watch)
            ack = await client.post(
                path + "/receipts",
                json={"kind": "READ", "throughMessageId": message_ids[-1]},
            )
        assert ack.status_code == 200, ack.text
        assert len(calls) == (2 if legacy_row else 1)
        assert "sender_id" in calls[0] and "payload" not in calls[0]
        if legacy_row:
            assert "payload" in calls[1]

        actor = author
        params = {"view": "groups-v1", "receiptView": "watermarks-v1"}
        first = await client.get(root + "/sync", params=params)
        actor = second_author
        second = await client.get(root + "/sync", params=params)
        for response in (first, second):
            assert response.status_code == 200, response.text
            [receipt] = [
                item["receipt"]
                for item in response.json()["items"]
                if "receipt" in item
            ]
            assert receipt == ack.json()["watermark"]
