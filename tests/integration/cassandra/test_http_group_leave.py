from uuid import uuid7

import httpx2
import pytest
from cassandra import OperationTimedOut

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_member_recovers_own_leave_after_restart_and_replays_after_rejoin(
    cassandra_session, monkeypatch
):
    owner, member, outsider, group_id = (uuid7() for _ in range(4))
    actor = owner

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, member}

        async def require_registered(self, user_id):
            assert user_id == member

    def client():
        runtime = MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"x" * 32)
        )
        app = create_app(runtime=runtime)
        app.dependency_overrides[get_actor] = lambda: actor
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        )

    root = "/api/v1/dialogues"
    leave = f"{root}/{group_id}/leave"
    listing = root + "/?view=groups-v1"
    sync = root + "/sync?view=groups-v1"
    key = {"Idempotency-Key": str(uuid7())}
    async with client() as first:
        created = await first.post(
            root + "/groups",
            headers={"Idempotency-Key": str(group_id)},
            json={"title": "Private group", "initialMemberIds": [str(member)]},
        )
        assert created.status_code == 200
        protected = await first.post(leave, headers=key)
        assert protected.status_code == 409
        assert protected.json()["code"] == "owner_protected"
        actor = member
        cursor = (await first.get(sync)).json()["cursor"]
        execute = cassandra_session.execute_async

        def interrupt_notice(query, parameters=None, **kwargs):
            if "INSERT INTO user_sync" in str(query) and parameters[0] == member:
                raise OperationTimedOut()
            return execute(query, parameters, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(cassandra_session, "execute_async", interrupt_notice)
            assert (await first.post(leave, headers=key)).status_code == 503
        assert (await first.get(listing)).json()["items"] == []

    async with client() as restarted:
        for _ in range(2):
            replay = await restarted.post(leave, headers=key)
            assert replay.status_code == 204 and replay.content == b""
        notice_page = (await restarted.get(sync + "&cursor=" + cursor)).json()
        (notice,) = notice_page["items"]
        assert notice == {
            "eventId": notice["eventId"],
            "sequence": notice["sequence"],
            "type": "group.member_left",
            "dialogId": str(group_id),
            "message": None,
        }
        assert (await restarted.get(sync)).json()["items"] == [notice]
        assert (await restarted.get(sync + "&cursor=" + notice_page["cursor"])).json()[
            "items"
        ] == []
        fresh_key = {"Idempotency-Key": str(uuid7())}
        assert (await restarted.post(leave, headers=fresh_key)).status_code == 404
        actor = outsider
        assert (await restarted.post(leave, headers=key)).status_code == 404
        actor = owner
        assert (await restarted.post(leave, headers=key)).status_code == 409
        current = (await restarted.get(listing)).json()["items"]
        assert current[0]["participantIds"] == [str(owner)]
        rejoined = await restarted.post(
            f"{root}/{group_id}/members",
            headers=fresh_key,
            json={"userId": str(member)},
        )
        assert rejoined.json()["version"] == 3
        actor = member
        assert (await restarted.post(leave, headers=key)).status_code == 204
        assert (await restarted.get(listing)).json()["items"][0]["dialogId"] == str(
            group_id
        )
        resumed = await restarted.get(sync + "&cursor=" + cursor)
        assert resumed.status_code == 200, resumed.text
        (changed,) = resumed.json()["items"]
        assert changed["type"] == "group.members_changed"
        assert changed["dialogId"] == str(group_id)
        assert changed["message"] is None
        assert changed["sequence"] > notice["sequence"]


@pytest.mark.asyncio
async def test_leave_rejects_actor_in_request_body(cassandra_session):
    runtime = MessagingRuntime(cassandra_session, None, None, CursorCodec(b"x" * 32))
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = uuid7
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        response = await client.post(
            f"/api/v1/dialogues/{uuid7()}/leave",
            headers={"Idempotency-Key": str(uuid7())},
            json={"actorId": str(uuid7())},
        )
        assert response.status_code == 422
