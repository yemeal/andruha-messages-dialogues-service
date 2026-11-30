from uuid import uuid7

import httpx2
import pytest

from app.application.exceptions.dependencies import StorageUnavailableError
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.persistence.cassandra.projections.journal import (
    GroupChangeNotice,
)
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_full_group_journal_keeps_accepted_work_until_it_is_projected(
    cassandra_session, monkeypatch
):
    owner, group = uuid7(), uuid7()

    class Identity:
        async def require_registered_many(self, user_ids):
            assert user_ids == (owner,)

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"j" * 32)
    )
    monkeypatch.setattr(runtime.groups, "_max_working_commands", 1)
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: owner
    root = "/api/v1/dialogues"
    resource = f"{root}/{group}/group"
    sync = root + "/sync?view=groups-v1"
    append = runtime.views.journal.append

    async def interrupt_projection(user_id, change):
        if isinstance(change, GroupChangeNotice):
            raise StorageUnavailableError("Test interruption after acceptance")
        return await append(user_id, change)

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(group)},
            json={"title": "Original"},
        )
        assert created.status_code == 200
        cursor = (await client.get(sync)).json()["cursor"]
        first_key = {"Idempotency-Key": str(uuid7())}
        with monkeypatch.context() as fault:
            fault.setattr(runtime.views.journal, "append", interrupt_projection)
            accepted = await client.patch(
                resource, headers=first_key, json={"title": "Accepted"}
            )
            assert accepted.status_code == 503

        second_key = {"Idempotency-Key": str(uuid7())}
        blocked = await client.patch(
            resource, headers=second_key, json={"title": "Blocked"}
        )
        assert blocked.status_code == 503
        assert (await client.get(root + f"/{group}?view=groups-v1")).json()["group"][
            "title"
        ] == "Accepted"

    restarted = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"j" * 32)
    )
    await restarted.messages.repair_pending()
    restarted_app = create_app(runtime=restarted)
    restarted_app.dependency_overrides[get_actor] = lambda: owner
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=restarted_app), base_url="http://messages"
    ) as client:
        page = (await client.get(sync + "&cursor=" + cursor)).json()
        assert [item["type"] for item in page["items"]] == ["group.renamed"]
        resumed = await client.patch(
            resource, headers=second_key, json={"title": "Blocked"}
        )
        assert resumed.status_code == 200
        assert resumed.json()["version"] == 3
