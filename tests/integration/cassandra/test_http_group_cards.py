from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_group_card_shows_current_name_and_owner_after_old_command_replay(
    cassandra_session,
):
    owner, peer, dialog = uuid7(), uuid7(), uuid7()

    class Identity:
        async def require_registered_many(self, users):
            assert set(users) == {owner, peer}

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"c" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: owner
    root = "/api/v1/dialogues"
    resource = f"{root}/{dialog}"
    creation_key = {"Idempotency-Key": str(dialog)}
    creation = {"title": "Original", "initialMemberIds": [str(peer)]}
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        assert (
            await client.post(root + "/groups", headers=creation_key, json=creation)
        ).status_code == 200
        assert (
            await client.patch(
                resource + "/group",
                headers={"Idempotency-Key": str(uuid7())},
                json={"title": "Renamed"},
            )
        ).status_code == 200
        assert (
            await client.post(
                resource + "/ownership",
                headers={"Idempotency-Key": str(uuid7())},
                json={"newOwnerId": str(peer)},
            )
        ).status_code == 200
        latest = await client.post(
            root + "/groups", headers=creation_key, json=creation
        )
        assert latest.status_code == 200
        assert latest.json()["title"] == "Renamed" and latest.json()["ownerId"] == str(
            peer
        )
        (card,) = (await client.get(root + "/?view=groups-v1")).json()["items"]
        assert card["group"] == latest.json()
        assert (await client.get(root + "/")).json()["items"] == []
