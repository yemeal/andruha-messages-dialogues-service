import asyncio
from unittest.mock import AsyncMock
from uuid import uuid7

import httpx2
import pytest

from app.application.ports.identity.registered_users import RegisteredUsersProtocol
from app.application.services.outbox_publisher import OutboxPublisher
from app.domain.clock import utc_now
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.messaging.command_execution import CassandraCommandExecution
from app.infrastructure.messaging.kafka_commands import COMMAND_PRODUCER, SendEnvelope
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_kafka_send_rejection_is_recoverable_by_its_author_before_the_push(
    cassandra_session,
) -> None:
    author, other, dialog, client_id = (uuid7() for _ in range(4))
    actor = author
    session = AsyncCassandraSession(cassandra_session)
    command = SendEnvelope.model_validate(
        {
            "commandId": str(uuid7()),
            "commandType": "message.send.v1",
            "schemaVersion": 1,
            "issuedAt": utc_now().isoformat(),
            "producer": COMMAND_PRODUCER,
            "correlationId": str(uuid7()),
            "payload": {
                "userId": str(author),
                "dialogId": str(dialog),
                "clientMessageId": str(client_id),
                "text": "Личный черновик",
                "attachmentIds": [],
            },
        }
    )
    runtime = MessagingRuntime(
        session, AsyncMock(spec=RegisteredUsersProtocol), None, CursorCodec(b"s" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    path = "/api/v1/dialogues/sync"

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        groups = {"view": "groups-v1"}
        baseline = await client.get(path, params=groups)
        assert baseline.status_code == 200, baseline.text
        groups["cursor"] = baseline.json()["cursor"]
        legacy_baseline = await client.get(path)
        assert legacy_baseline.status_code == 200, legacy_baseline.text
        legacy_cursor = legacy_baseline.json()["cursor"]
        publications = []

        async def publish(_topic, key, envelope):
            observed_sync = await client.get(path, params=groups)
            publications.append((key, envelope, observed_sync))

        relay = OutboxPublisher(runtime.messages.outbox, publish)
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            processing = tasks.create_task(CassandraCommandExecution(session)(command))
            while not processing.done():
                await relay.publish_batch()
                await asyncio.sleep(0.05)

        [(key, envelope, observed_sync)] = publications
        assert key == str(author)
        assert observed_sync.status_code == 200, observed_sync.text
        [notice] = observed_sync.json()["items"]
        assert notice == {
            "sequence": 1,
            "eventId": envelope["eventId"],
            "type": "message.rejected.v1",
            "dialogId": str(dialog),
            "message": None,
            "sendRejection": {
                "clientMessageId": str(client_id),
                "code": "dialog.not_found",
            },
        }

        await CassandraCommandExecution(session)(command)
        replay = await client.get(path, params=groups)
        assert replay.status_code == 200, replay.text
        assert replay.json()["items"] == [notice]
        legacy = await client.get(path, params={"cursor": legacy_cursor})
        assert legacy.status_code == 200, legacy.text
        assert legacy.json()["items"] == []
        assert legacy.json()["cursor"] != legacy_cursor

        actor = other
        other_sync = await client.get(path, params={"view": "groups-v1"})
        assert other_sync.status_code == 200, other_sync.text
        assert other_sync.json()["items"] == []
