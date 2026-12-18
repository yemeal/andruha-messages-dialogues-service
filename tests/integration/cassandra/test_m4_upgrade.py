from datetime import timedelta
from shutil import copyfile
from uuid import uuid7

import httpx2
import pytest

from app.domain.clock import utc_now
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.messaging.command_execution import CassandraCommandExecution
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.schema.runner import (
    SCHEMA,
    MigrationRunner,
)
from app.infrastructure.security.cursors import CursorCodec

ROOT = "/api/v1/dialogues"


class RegisteredAccounts:
    async def require_registered(self, user_id):
        assert user_id is not None


@pytest.mark.asyncio
async def test_m4_upgrade_preserves_v006_send_cursors_and_pending_event(
    unmigrated_cassandra_session, tmp_path
):
    session = unmigrated_cassandra_session
    for migration in SCHEMA.glob("V00[1-6]__*.cql"):
        copyfile(migration, tmp_path / migration.name)
    baseline = MigrationRunner(session, tmp_path)
    assert [migration.version for migration in await baseline.migrate()] == list(
        range(1, 7)
    )
    previous_history = await baseline.history()

    actor = uuid7()
    cursor_codec = CursorCodec(b"m" * 32)

    def open_http():
        runtime = MessagingRuntime(session, RegisteredAccounts(), None, cursor_codec)
        app = create_app(runtime=runtime)
        app.dependency_overrides[get_actor] = lambda: actor
        return runtime, httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        )

    runtime, client = open_http()
    replay = {"clientMessageId": str(uuid7()), "text": "Существующая отправка"}
    async with client:
        saved = (await client.post(f"{ROOT}/saved")).raise_for_status().json()["dialog"]
        direct = (
            (await client.post(f"{ROOT}/direct", json={"peerId": str(uuid7())}))
            .raise_for_status()
            .json()["dialog"]
        )
        messages = f"{ROOT}/{saved['dialogId']}/messages"
        first = (await client.post(messages, json=replay)).raise_for_status().json()
        second = (
            (
                await client.post(
                    messages,
                    json={
                        "clientMessageId": str(uuid7()),
                        "text": "Следующая позиция",
                    },
                )
            )
            .raise_for_status()
            .json()["message"]
        )
        history = (
            (await client.get(messages, params={"limit": 1})).raise_for_status().json()
        )
        cards = (
            (await client.get(f"{ROOT}/", params={"limit": 1}))
            .raise_for_status()
            .json()
        )
        sync = (
            (await client.get(f"{ROOT}/sync", params={"limit": 1}))
            .raise_for_status()
            .json()
        )
    claimed_at = utc_now()
    (pending,) = await runtime.messages.outbox.claim_batch(
        owner_token=uuid7(),
        claimed_at=claimed_at,
        claim_expires_at=claimed_at + timedelta(seconds=30),
        limit=1,
    )

    upgraded = MigrationRunner(session)
    assert [migration.version for migration in await upgraded.migrate()] == [
        7,
        8,
        9,
        10,
    ]
    current_history = await upgraded.history()
    assert [record.checksum for record in current_history[:6]] == [
        record.checksum for record in previous_history
    ]
    await CassandraCommandExecution(AsyncCassandraSession(session)).validate_schema()

    upgraded_runtime, client = open_http()
    async with client:
        assert (
            await client.post(messages, json=replay)
        ).raise_for_status().json() == first
        returned = (
            (
                await client.get(
                    messages,
                    params={
                        "cursor": history["nextCursor"],
                    },
                )
            )
            .raise_for_status()
            .json()["items"]
        )
        assert returned == [second]
        more_cards = (
            (
                await client.get(
                    f"{ROOT}/",
                    params={
                        "cursor": cards["nextCursor"],
                    },
                )
            )
            .raise_for_status()
            .json()["items"]
        )
        assert [card["dialogId"] for card in more_cards] == [direct["dialogId"]]
        more_sync = (
            (
                await client.get(
                    f"{ROOT}/sync",
                    params={
                        "cursor": sync["cursor"],
                    },
                )
            )
            .raise_for_status()
            .json()["items"]
        )
        assert more_sync[0]["sequence"] == sync["items"][-1]["sequence"] + 1
    recovered_at = claimed_at + timedelta(minutes=2)
    recovered = await upgraded_runtime.messages.outbox.claim_batch(
        owner_token=uuid7(),
        claimed_at=recovered_at,
        claim_expires_at=recovered_at + timedelta(seconds=30),
        limit=20,
    )
    assert {record.id: record.payload for record in recovered}[
        pending.id
    ] == pending.payload
