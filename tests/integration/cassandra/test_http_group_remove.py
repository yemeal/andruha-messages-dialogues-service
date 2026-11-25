from uuid import uuid7

import httpx2
import pytest
from cassandra import OperationTimedOut

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_exclusion_recovers_one_private_sync_notice_and_replay_preserves_rejoin(
    cassandra_session, monkeypatch
):
    owner, peer, target, outsider = (uuid7() for _ in range(4))
    group_id = uuid7()
    actor = owner

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, peer}

        async def require_registered(self, user_id):
            assert user_id == target

    def client():
        runtime = MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"x" * 32)
        )
        app = create_app(runtime=runtime)
        app.dependency_overrides[get_actor] = lambda: actor
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        )

    members = f"/api/v1/dialogues/{group_id}/members"
    listing = "/api/v1/dialogues/?view=groups-v1"
    sync = "/api/v1/dialogues/sync?view=groups-v1"
    remove_key = {"Idempotency-Key": str(uuid7())}
    add_body = {"userId": str(target)}
    create_body = {"title": "Private group", "initialMemberIds": [str(peer)]}
    create_key = {"Idempotency-Key": str(group_id)}
    async with client() as first:
        created = await first.post(
            "/api/v1/dialogues/groups", headers=create_key, json=create_body
        )
        assert created.status_code == 200
        actor = peer
        assert (
            await first.post(
                members, headers={"Idempotency-Key": str(uuid7())}, json=add_body
            )
        ).status_code == 200
        actor = target
        assert (await first.get(listing)).json()["items"][0]["dialogId"] == str(
            group_id
        )
        before = (await first.get(sync)).json()["cursor"]
        actor = peer
        execute = cassandra_session.execute_async

        def interrupt_notice(query, parameters=None, **kwargs):
            if "INSERT INTO user_sync" in str(query) and parameters[0] == target:
                raise OperationTimedOut()
            return execute(query, parameters, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(cassandra_session, "execute_async", interrupt_notice)
            interrupted = await first.delete(f"{members}/{target}", headers=remove_key)
            assert interrupted.status_code == 503, interrupted.text
        actor = target
        assert (await first.get(listing)).json()["items"] == []

    async with client() as restarted:
        actor = peer
        for _ in range(2):
            removed = await restarted.delete(f"{members}/{target}", headers=remove_key)
            assert removed.status_code == 204
            assert not removed.content
        cards = (await restarted.get(listing)).json()["items"]
        assert set(cards[0]["participantIds"]) == {str(owner), str(peer)}
        actor = target
        page = (await restarted.get(sync + "&cursor=" + before)).json()
        assert not page["hasMore"]
        assert len(page["items"]) == 1
        notice = page["items"][0]
        assert notice == {
            "sequence": notice["sequence"],
            "eventId": notice["eventId"],
            "type": "group.member_removed",
            "dialogId": str(group_id),
            "message": None,
        }
        assert (await restarted.get(sync)).json()["items"] == [notice]
        assert (await restarted.get("/api/v1/dialogues/sync")).json()["items"] == []
        actor = outsider
        assert (
            await restarted.delete(f"{members}/{target}", headers=remove_key)
        ).status_code == 404
        actor = peer
        assert (
            await restarted.delete(
                f"{members}/{owner}", headers={"Idempotency-Key": str(uuid7())}
            )
        ).status_code == 409
        assert (
            await restarted.delete(f"{members}/{owner}", headers=remove_key)
        ).status_code == 409
        rejoined = await restarted.post(
            members, headers={"Idempotency-Key": str(uuid7())}, json=add_body
        )
        assert rejoined.json()["version"] == 4
        assert (
            await restarted.delete(f"{members}/{target}", headers=remove_key)
        ).status_code == 204
        actor = owner
        latest = await restarted.post(
            "/api/v1/dialogues/groups", headers=create_key, json=create_body
        )
        assert latest.json()["version"] == 4
        actor = target
        assert len((await restarted.get(listing)).json()["items"]) == 1
        resumed = await restarted.get(sync + "&cursor=" + before)
        assert resumed.status_code == 200, resumed.text
        (changed,) = resumed.json()["items"]
        assert changed["type"] == "group.members_changed"
        assert changed["dialogId"] == str(group_id)
        assert changed["message"] is None
        assert changed["sequence"] > notice["sequence"]
