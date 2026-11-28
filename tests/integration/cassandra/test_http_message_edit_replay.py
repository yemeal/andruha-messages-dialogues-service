from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["direct", "saved", "groups"])
async def test_edit_replay_keeps_latest_text_in_every_dialog(cassandra_session, kind):
    author, peer = uuid7(), uuid7()
    root = "/api/v1/dialogues"

    class Identity:
        async def require_registered(self, user_id):
            assert user_id in {author, peer}

        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {author, peer}

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"c" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: author
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        if kind == "groups":
            created = await client.post(
                root + "/groups",
                headers={"Idempotency-Key": str(uuid7())},
                json={"title": "Replay", "initialMemberIds": [str(peer)]},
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
        messages = f"{root}/{dialog_id}/messages"
        send = {"clientMessageId": str(uuid7()), "text": "A"}
        sent = await client.post(messages, json=send)
        assert sent.status_code == 200
        original = sent.json()["message"]
        point = messages + "/" + original["messageId"]
        first_key = {"Idempotency-Key": str(uuid7()), "If-Match": '"1"'}
        first = await client.patch(point, headers=first_key, json={"text": "B"})
        assert first.status_code == 200, first.text
        assert first.json()["version"] == 2
        latest = await client.patch(
            point,
            headers={"Idempotency-Key": str(uuid7()), "If-Match": '"2"'},
            json={"text": "C"},
        )
        assert latest.status_code == 200
        assert latest.json()["version"] == 3
        replayed = await client.patch(point, headers=first_key, json={"text": " B "})
        assert replayed.json() == first.json()
        reused = await client.patch(
            point, headers={**first_key, "If-Match": '"3"'}, json={"text": "B"}
        )
        assert reused.status_code == 409
        stale = await client.patch(
            point,
            headers={"Idempotency-Key": str(uuid7()), "If-Match": '"2"'},
            json={"text": "stale"},
        )
        assert stale.status_code == 412
        noop = await client.patch(
            point,
            headers={"Idempotency-Key": str(uuid7()), "If-Match": '"3"'},
            json={"text": " C "},
        )
        assert noop.json() == latest.json()
        send_replay = await client.post(messages, json={**send, "text": "replayed"})
        assert send_replay.status_code == 200, send_replay.text
        assert send_replay.json()["message"] == latest.json()
        assert (await client.get(messages)).json()["items"] == [latest.json()]
        sync = (await client.get(root + "/sync?view=groups-v1")).json()["items"]
        assert [
            change["message"]["version"]
            for change in sync
            if change["type"] == "message.edited.v1"
        ] == [2, 3]
