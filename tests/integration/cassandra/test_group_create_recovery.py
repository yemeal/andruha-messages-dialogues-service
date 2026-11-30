from uuid import uuid7

import httpx2
import pytest
from cassandra import OperationTimedOut

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_group_create_retry_repairs_second_card_after_restart(
    cassandra_session, monkeypatch
):
    owner, member, group_id = uuid7(), uuid7(), uuid7()
    actor = owner
    registrations = []

    class Identity:
        async def require_registered_many(self, user_ids):
            registrations.append(set(user_ids))

    def client():
        runtime = MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"x" * 32)
        )
        app = create_app(runtime=runtime)
        app.dependency_overrides[get_actor] = lambda: actor
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        )

    path = "/api/v1/dialogues/groups"
    headers = {"Idempotency-Key": str(group_id)}
    body = {"title": "Study group", "initialMemberIds": [str(member)]}
    listing = "/api/v1/dialogues/?view=groups-v1"
    execute = cassandra_session.execute_async

    def interrupt_second_card(query, parameters=None, **kwargs):
        if "INSERT INTO user_dialogs" in str(query) and parameters[0] == member:
            raise OperationTimedOut()
        return execute(query, parameters, **kwargs)

    async with client() as first:
        with monkeypatch.context() as fault:
            fault.setattr(cassandra_session, "execute_async", interrupt_second_card)
            response = await first.post(path, headers=headers, json=body)
            assert response.status_code == 503, response.text
        assert [d["dialogId"] for d in (await first.get(listing)).json()["items"]] == [
            str(group_id)
        ]
        actor = member
        assert (await first.get(listing)).json()["items"] == []

    actor = owner
    async with client() as restarted:
        for _ in range(2):
            replay = await restarted.post(path, headers=headers, json=body)
            assert replay.status_code == 200, replay.text
            assert replay.json()["dialogId"] == str(group_id)
        changed = await restarted.post(
            path, headers=headers, json=body | {"title": "B"}
        )
        assert changed.status_code == 409
        for viewer in (owner, member):
            actor = viewer
            cards = (await restarted.get(listing)).json()["items"]
            assert [(card["dialogId"], card["kind"]) for card in cards] == [
                (str(group_id), "GROUP")
            ]
            assert (await restarted.get("/api/v1/dialogues/")).json()["items"] == []
    assert registrations == [{owner, member}]
