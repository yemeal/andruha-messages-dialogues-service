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
async def test_kafka_send_retry_after_http_edit_keeps_the_first_outcome(
    cassandra_session,
) -> None:
    sender, recipient, client_id = (uuid7() for _ in range(3))
    session = AsyncCassandraSession(cassandra_session)
    runtime = MessagingRuntime(
        session, AsyncMock(spec=RegisteredUsersProtocol), None, CursorCodec(b"e" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: sender

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        root = "/api/v1/dialogues"
        created = await client.post(root + "/direct", json={"peerId": str(recipient)})
        assert created.status_code == 201, created.text
        dialog_id = created.json()["dialog"]["dialogId"]
        collection = f"{root}/{dialog_id}/messages"
        sent = await client.post(
            collection,
            json={"clientMessageId": str(client_id), "text": "Исходный текст"},
        )
        assert sent.status_code == 200, sent.text
        accepted = sent.json()["message"]
        path = f"{collection}/{accepted['messageId']}"
        edited = await client.patch(
            path,
            json={"text": "Новый текст"},
            headers={
                "If-Match": f'"{accepted["version"]}"',
                "Idempotency-Key": str(uuid7()),
            },
        )
        assert edited.status_code == 200, edited.text

        publish = AsyncMock()
        relay = OutboxPublisher(runtime.messages.outbox, publish)
        await relay.publish_batch()
        original = [
            call.args[2]
            for call in publish.await_args_list
            if call.args[2]["eventType"]
            in ("message.persisted.v1", "message.created.v1")
        ]
        assert len(original) == 2
        assert all(event["correlationId"] == str(client_id) for event in original)
        publish.reset_mock()

        retry = SendEnvelope.model_validate(
            {
                "commandId": str(uuid7()),
                "commandType": "message.send.v1",
                "schemaVersion": 1,
                "issuedAt": utc_now().isoformat(),
                "producer": COMMAND_PRODUCER,
                "correlationId": str(uuid7()),
                "payload": {
                    "userId": str(sender),
                    "dialogId": dialog_id,
                    "clientMessageId": str(client_id),
                    "text": "Новый текст",
                    "attachmentIds": [],
                },
            }
        )
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            processing = tasks.create_task(CassandraCommandExecution(session)(retry))
            while not processing.done():
                await relay.publish_batch()
                await asyncio.sleep(0.05)

        publish.assert_not_awaited()
        history = await client.get(collection)
        assert history.status_code == 200, history.text
        [message] = history.json()["items"]
        assert message["messageId"] == accepted["messageId"]
        assert message["position"] == accepted["position"]
        assert message["text"] == "Новый текст"
