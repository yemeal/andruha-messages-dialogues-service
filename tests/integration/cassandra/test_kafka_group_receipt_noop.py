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
from app.infrastructure.messaging.kafka_commands import (
    COMMAND_PRODUCER,
    ReceiptEnvelope,
)
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.repositories.command_rejections import (
    CassandraCommandRejections,
)
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_group_receipt_noop_replay_preserves_outcome_after_removal(
    cassandra_session,
) -> None:
    owner, reader, group = (uuid7() for _ in range(3))
    actor = owner
    session = AsyncCassandraSession(cassandra_session)
    runtime = MessagingRuntime(
        session, AsyncMock(spec=RegisteredUsersProtocol), None, CursorCodec(b"n" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        root = "/api/v1/dialogues"
        path = f"{root}/{group}"
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(group)},
            json={"title": "Read replay", "initialMemberIds": [str(reader)]},
        )
        assert created.status_code == 200, created.text
        sent = await client.post(
            path + "/messages",
            json={"clientMessageId": str(uuid7()), "text": "Incoming message"},
        )
        assert sent.status_code == 200, sent.text
        message_id = sent.json()["message"]["messageId"]
        body = {"kind": "READ", "throughMessageId": message_id}

        actor = reader
        advanced = await client.post(path + "/receipts", json=body)
        assert advanced.status_code == 200, advanced.text
        assert advanced.json()["changed"] is True
        publish = AsyncMock()
        relay = OutboxPublisher(runtime.messages.outbox, publish)
        while await relay.publish_batch():
            pass
        publish.reset_mock()

        noop = ReceiptEnvelope.model_validate(
            {
                "commandId": str(uuid7()),
                "commandType": "receipt.advance.v1",
                "schemaVersion": 1,
                "issuedAt": utc_now().isoformat(),
                "producer": COMMAND_PRODUCER,
                "correlationId": str(uuid7()),
                "payload": {"userId": str(reader), "dialogId": str(group), **body},
            }
        )
        await CassandraCommandExecution(session)(noop)
        assert await relay.publish_batch() == 0

        actor = owner
        removed = await client.delete(
            f"{path}/members/{reader}", headers={"Idempotency-Key": str(uuid7())}
        )
        assert removed.status_code == 204, removed.text
        actor = reader
        fresh = await client.post(path + "/receipts", json=body)
        assert fresh.status_code == 404, fresh.text

        await CassandraCommandExecution(session)(noop)
        assert await CassandraCommandRejections(session).get(noop.command_id) is None
        assert await relay.publish_batch() == 0
        publish.assert_not_awaited()
