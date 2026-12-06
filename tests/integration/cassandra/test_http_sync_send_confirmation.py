from uuid import UUID, uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_sync_confirms_deleted_send_only_to_author(cassandra_session):
    author, recipient, dialog, client_message = [str(uuid7()) for _ in range(4)]
    identity = author

    class RegisteredUsers:
        async def require_registered_many(self, user_ids):
            assert {str(user) for user in user_ids} == {author, recipient}

    runtime = MessagingRuntime(
        cassandra_session, RegisteredUsers(), None, CursorCodec(b"s" * 32)
    )
    app = create_app(runtime=runtime)

    def actor():
        return UUID(identity)

    app.dependency_overrides[get_actor] = actor
    root = "/api/v1/dialogues"
    sync = root + "/sync"
    params = {"view": "groups-v1", "messageView": "tombstones-v1"}
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": dialog},
            json={"title": "Reconnect", "initialMemberIds": [recipient]},
        )
        assert created.status_code == 200
        cursor = (await client.get(sync, params=params)).json()["cursor"]
        path = f"{root}/{dialog}/messages"
        sent = await client.post(
            path, json={"clientMessageId": client_message, "text": "gone"}
        )
        assert sent.status_code == 200
        message_id = sent.json()["message"]["messageId"]
        deleted = await client.delete(
            f"{path}/{message_id}", headers={"Idempotency-Key": str(uuid7())}
        )
        assert deleted.status_code == 200

        earlier_view = await client.get(sync, params=params | {"cursor": cursor})
        assert all(
            "sendConfirmation" not in item for item in earlier_view.json()["items"]
        )
        opted_in = params | {"sendView": "confirmations-v1"}
        replay = await client.get(sync, params=opted_in | {"cursor": cursor})
        assert replay.status_code == 200
        [persisted] = [
            item
            for item in replay.json()["items"]
            if item["type"] == "message.persisted.v1"
        ]
        assert persisted["message"] == deleted.json()
        assert persisted["sendConfirmation"] == {"clientMessageId": client_message}

        identity = recipient
        read = await client.get(sync, params=opted_in)
        assert any(item["message"] == deleted.json() for item in read.json()["items"])
        assert all("sendConfirmation" not in item for item in read.json()["items"])
