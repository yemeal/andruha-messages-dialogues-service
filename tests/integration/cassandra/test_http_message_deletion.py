from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "denied_status"), [("direct", 403), ("saved", 404), ("groups", 403)]
)
async def test_delete_for_everyone_sanitizes_old_replays(
    cassandra_session, kind, denied_status
):
    author, peer, observer = uuid7(), uuid7(), uuid7()
    actor = peer if kind == "groups" else author
    root = "/api/v1/dialogues"

    class Identity:
        async def require_registered(self, user_id):
            assert user_id in {author, peer}

        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {author, peer, observer}

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"c" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        if kind == "groups":
            created = await client.post(
                root + "/groups",
                headers={"Idempotency-Key": str(uuid7())},
                json={
                    "title": "Deletion",
                    "initialMemberIds": [str(author), str(observer)],
                },
            )
            assert created.status_code == 200
            dialog_id = created.json()["dialogId"]
        else:
            created = await client.post(
                root + "/" + kind,
                json={"peerId": str(peer)} if kind == "direct" else None,
            )
            assert created.status_code == 201
            dialog_id = created.json()["dialog"]["dialogId"]

        actor = author
        resource = f"{root}/{dialog_id}"
        messages = resource + "/messages"
        send = {"clientMessageId": str(uuid7()), "text": "private original"}
        sent = await client.post(messages, json=send)
        assert sent.status_code == 200
        original = sent.json()["message"]
        message_id = original["messageId"]
        point = messages + "/" + message_id
        edit_headers = {"Idempotency-Key": str(uuid7()), "If-Match": '"1"'}
        edit = {"text": "private edit"}
        edited = await client.patch(point, headers=edit_headers, json=edit)
        assert edited.status_code == 200, edited.text

        actor = observer if kind == "groups" else peer
        delete_headers = {"Idempotency-Key": str(uuid7())}
        denied = await client.delete(point, headers=delete_headers)
        assert denied.status_code == denied_status, denied.text
        actor = peer if kind == "groups" else author
        deleted = await client.delete(point, headers=delete_headers)
        assert deleted.status_code == 200, deleted.text
        tombstone = {
            "dialogId": dialog_id,
            "messageId": message_id,
            "position": 1,
            "version": 3,
            "isDeleted": True,
        }
        assert deleted.json() == tombstone
        assert (await client.delete(point, headers=delete_headers)).json() == tombstone

        actor = author
        late_edit = await client.patch(point, headers=edit_headers, json=edit)
        assert late_edit.status_code == 200
        assert late_edit.json() == tombstone
        view = {"messageView": "tombstones-v1"}
        late_send = await client.post(
            messages, params=view, json={**send, "text": "replay"}
        )
        assert late_send.status_code == 200, late_send.text
        assert late_send.json() == {"message": tombstone}
        new_edit = await client.patch(
            point,
            headers={"Idempotency-Key": str(uuid7()), "If-Match": '"3"'},
            json={"text": "resurrect"},
        )
        assert new_edit.status_code == 409
        assert new_edit.json()["code"] == "message_deleted"
        redacted = {
            **edited.json(),
            "text": None,
            "attachmentIds": [],
            "version": 3,
        }
        assert (await client.get(point)).json() == redacted
        assert (await client.get(point, params=view)).json() == tombstone
        assert (await client.get(messages, params=view)).json()["items"] == [tombstone]
        card = (await client.get(resource, params=view)).json()
        assert card["lastPosition"] == 1
        assert card["lastMessage"] == tombstone
        sync = (
            await client.get(root + "/sync", params={**view, "view": "groups-v1"})
        ).json()["items"]
        assert sum(change["type"] == "message.deleted.v1" for change in sync) == 1
        assert {
            change["message"]["version"]
            for change in sync
            if change["message"] is not None
        } == {3}
        assert all(change["message"] in (None, tombstone) for change in sync)
