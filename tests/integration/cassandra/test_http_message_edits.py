from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_group_edit_survives_restart_and_reaches_history_and_sync(
    cassandra_session,
):
    author, recipient, group_id = (uuid7() for _ in range(3))
    root = "/api/v1/dialogues"
    messages = f"{root}/{group_id}/messages"
    sync = root + "/sync?view=groups-v1"
    cursor_codec = CursorCodec(b"c" * 32)

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {author, recipient}

    app = create_app(
        runtime=MessagingRuntime(cassandra_session, Identity(), None, cursor_codec)
    )
    app.dependency_overrides[get_actor] = lambda: author
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(group_id)},
            json={"title": "Edit history", "initialMemberIds": [str(recipient)]},
        )
        assert created.status_code == 200
        sent = await client.post(
            messages,
            json={"clientMessageId": str(uuid7()), "text": "draft"},
        )
        assert sent.status_code == 200
        original = sent.json()["message"]
        point = messages + "/" + original["messageId"]
        edited = await client.patch(
            point,
            json={"text": " corrected "},
            headers={"Idempotency-Key": str(uuid7()), "If-Match": '"1"'},
        )
        assert edited.status_code == 200, edited.text
        current = edited.json()
        assert current == {
            **original,
            "text": "corrected",
            "version": 2,
            "isEdited": True,
            "editedAt": current["editedAt"],
        }
        assert current["editedAt"] is not None

    app = create_app(
        runtime=MessagingRuntime(cassandra_session, Identity(), None, cursor_codec)
    )
    app.dependency_overrides[get_actor] = lambda: recipient
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        assert (await client.get(point)).json() == current
        assert (await client.get(messages)).json()["items"] == [current]
        assert (await client.get(f"{root}/{group_id}")).json()["lastMessage"] == current
        changes = (await client.get(sync)).json()["items"]
        assert [
            change["message"]
            for change in changes
            if change["type"] == "message.edited.v1"
        ] == [current]
