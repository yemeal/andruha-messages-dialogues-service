from uuid import uuid7

import httpx2
import pytest
from cassandra import OperationTimedOut

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_restart_repairs_missing_group_card_without_http_retry(
    cassandra_session, monkeypatch
):
    owner, peer, group = uuid7(), uuid7(), uuid7()

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, peer}

    def start(actor):
        runtime = MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"c" * 32)
        )
        app = create_app(runtime=runtime)
        app.dependency_overrides[get_actor] = lambda: actor
        return runtime, httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        )

    _, first = start(owner)
    root = "/api/v1/dialogues"
    execute = cassandra_session.execute_async

    def fail_card(query, parameters=None, **kwargs):
        if "INSERT INTO user_dialogs" in str(query) and parameters[0] == peer:
            raise OperationTimedOut()
        return execute(query, parameters, **kwargs)

    async with first:
        with monkeypatch.context() as fault:
            fault.setattr(cassandra_session, "execute_async", fail_card)
            response = await first.post(
                root + "/groups",
                headers={"Idempotency-Key": str(group)},
                json={"title": "Cold repair", "initialMemberIds": [str(peer)]},
            )
            assert response.status_code == 503
    runtime, second = start(peer)
    async with second:
        await runtime.messages.repair_pending(limit=32)
        cards = (await second.get(root + "/?view=groups-v1")).json()["items"]
        assert [card["dialogId"] for card in cards] == [str(group)]
