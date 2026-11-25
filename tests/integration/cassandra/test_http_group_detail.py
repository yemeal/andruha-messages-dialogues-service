from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_group_detail_keeps_member_ids_without_profile_service(cassandra_session):
    actor, dialog = uuid7(), uuid7()

    class Identity:
        async def require_registered_many(self, user_ids):
            assert tuple(user_ids) == (actor,)

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"c" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        root = "/api/v1/dialogues"
        response = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(dialog)},
            json={"title": "Members"},
        )
        assert response.status_code == 200
        detail = (await client.get(f"{root}/{dialog}?view=groups-v1")).json()
        assert detail["group"] == response.json()
        assert detail["participantIds"] == [str(actor)]
        assert detail["profiles"] == []
