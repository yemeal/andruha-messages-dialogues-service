from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_new_member_reads_prior_text_and_exclusion_revokes_old_cursors(
    cassandra_session,
):
    owner, member, newcomer, group_id = (uuid7() for _ in range(4))
    actor = owner

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, member}

        async def require_registered(self, user_id):
            assert user_id == newcomer

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"c" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    root = "/api/v1/dialogues"
    resource = f"{root}/{group_id}"
    messages = resource + "/messages"
    sync = root + "/sync?view=groups-v1"
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(group_id)},
            json={"title": "History", "initialMemberIds": [str(member)]},
        )
        assert created.status_code == 200
        sent = await client.post(
            messages, json={"clientMessageId": str(uuid7()), "text": "before join"}
        )
        assert sent.status_code == 200
        assert sent.json()["message"]["position"] == 1
        added = await client.post(
            resource + "/members",
            headers={"Idempotency-Key": str(uuid7())},
            json={"userId": str(newcomer)},
        )
        assert added.status_code == 200
        actor = newcomer
        before = (await client.get(sync)).json()["cursor"]
        body = {"clientMessageId": str(uuid7()), "text": "still in history"}
        sent = await client.post(messages, json=body)
        assert sent.status_code == 200
        accepted = sent.json()["message"]
        assert accepted["position"] == 2
        assert (await client.post(messages, json=body)).json()["message"] == accepted
        first = (await client.get(messages + "?limit=1")).json()
        assert first["items"][0]["text"] == "before join"
        point = messages + "/" + accepted["messageId"]
        assert (await client.get(point)).json() == accepted
        actor = member
        assert any(
            e["message"] == accepted for e in (await client.get(sync)).json()["items"]
        )
        assert (await client.get(root + "/sync")).json()["items"] == []
        removed = await client.delete(
            resource + "/members/" + str(newcomer),
            headers={"Idempotency-Key": str(uuid7())},
        )
        assert removed.status_code == 204
        assert (await client.get(point)).json() == accepted
        actor = newcomer
        assert (await client.get(point)).status_code == 404
        assert (
            await client.get(messages + "?cursor=" + first["nextCursor"])
        ).status_code == 404
        assert (await client.post(messages, json=body)).status_code == 404
        visible = (await client.get(sync + "&cursor=" + before)).json()["items"]
        assert [e["type"] for e in visible] == ["group.member_removed"]
