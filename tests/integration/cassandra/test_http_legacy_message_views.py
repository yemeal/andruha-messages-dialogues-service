from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_deleted_message_keeps_the_closed_v1_shape_until_view_is_selected(
    cassandra_session,
):
    author = uuid7()

    class Identity:
        async def require_registered(self, user_id):
            assert user_id == author

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"v" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: author
    root = "/api/v1/dialogues"
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(root + "/saved")
        dialog_id = created.json()["dialog"]["dialogId"]
        card = f"{root}/{dialog_id}"
        messages = card + "/messages"
        body = {"clientMessageId": str(uuid7()), "text": "Content to remove"}
        original = (await client.post(messages, json=body)).json()["message"]
        point = messages + "/" + original["messageId"]
        old_page = await client.get(root + "/sync", params={"limit": 1})
        cursor = old_page.json()["cursor"]
        removed = await client.delete(point, headers={"Idempotency-Key": str(uuid7())})
        assert removed.status_code == 200
        compact = {
            "dialogId": dialog_id,
            "messageId": original["messageId"],
            "position": 1,
            "version": 2,
            "isDeleted": True,
        }
        assert removed.json() == compact

        redacted = {**original, "text": None, "attachmentIds": [], "version": 2}
        assert (await client.get(point)).json() == redacted
        assert (await client.get(messages)).json()["items"] == [redacted]
        assert (await client.get(card)).json()["lastMessage"] == redacted
        listed = (await client.get(root + "/")).json()["items"]
        assert listed[0]["lastMessage"] == redacted
        replay = await client.post(messages, json=body)
        assert replay.status_code == 200 and replay.json()["message"] == redacted
        resumed = await client.get(root + "/sync", params={"cursor": cursor})
        assert [item["message"] for item in resumed.json()["items"]] == [redacted]

        opts = {"messageView": "tombstones-v1"}
        assert (await client.get(point, params=opts)).json() == compact
        assert (await client.get(messages, params=opts)).json()["items"] == [compact]
        assert (await client.get(card, params=opts)).json()["lastMessage"] == compact
        modern = await client.get(root + "/sync", params={**opts, "cursor": cursor})
        assert [item["message"] for item in modern.json()["items"]] == [compact]
