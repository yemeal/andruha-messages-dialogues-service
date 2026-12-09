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
from app.infrastructure.persistence.cassandra.repositories.command_rejections import (
    CassandraCommandRejections,
)
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_kafka_send_keeps_http_acceptance_before_sender_removal(
    cassandra_session,
):
    owner, sender, client_id = uuid7(), uuid7(), uuid7()
    actor = owner
    observed_absence = asyncio.Event()
    release = asyncio.Event()

    class KafkaSession(AsyncCassandraSession):
        async def execute(self, query, parameters=None, **options):
            result = await super().execute(query, parameters, **options)
            if (
                not observed_absence.is_set()
                and parameters == (sender, client_id)
                and getattr(query, "query_string", "").startswith(
                    "SELECT * FROM message_sends"
                )
            ):
                observed_absence.set()
                await release.wait()
            return result

    session = AsyncCassandraSession(cassandra_session)
    runtime = MessagingRuntime(
        session, AsyncMock(spec=RegisteredUsersProtocol), None, CursorCodec(b"h" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    root = "/api/v1/dialogues"
    command_id = uuid7()
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        group = (
            (
                await client.post(
                    f"{root}/groups",
                    headers={"Idempotency-Key": str(uuid7())},
                    json={
                        "title": "Параллельная отправка",
                        "initialMemberIds": [str(sender)],
                    },
                )
            )
            .raise_for_status()
            .json()
        )
        dialog_id = group["dialogId"]
        command = SendEnvelope.model_validate(
            {
                "commandId": str(command_id),
                "commandType": "message.send.v1",
                "schemaVersion": 1,
                "issuedAt": utc_now().isoformat(),
                "producer": COMMAND_PRODUCER,
                "correlationId": str(uuid7()),
                "payload": {
                    "userId": str(sender),
                    "dialogId": dialog_id,
                    "clientMessageId": str(client_id),
                    "text": "Сохранено до исключения",
                    "attachmentIds": [],
                },
            }
        )
        published = AsyncMock()
        relay = OutboxPublisher(runtime.messages.outbox, published)
        async with asyncio.timeout(25), asyncio.TaskGroup() as work:
            kafka = work.create_task(
                CassandraCommandExecution(KafkaSession(cassandra_session))(command)
            )
            await observed_absence.wait()
            actor = sender
            accepted = (
                (
                    await client.post(
                        f"{root}/{dialog_id}/messages",
                        json={
                            "clientMessageId": str(client_id),
                            "text": "Сохранено до исключения",
                        },
                    )
                )
                .raise_for_status()
                .json()["message"]
            )
            actor = owner
            removed = await client.delete(
                f"{root}/{dialog_id}/members/{sender}",
                headers={"Idempotency-Key": str(uuid7())},
            )
            assert removed.status_code == 204
            assert await relay.publish_batch() == 2
            published.reset_mock()
            release.set()
            while not kafka.done():
                await relay.publish_batch()
                await asyncio.sleep(0.05)

        published.assert_not_awaited()
        assert await CassandraCommandRejections(session).get(command_id) is None
        history = await client.get(f"{root}/{dialog_id}/messages")
        assert history.raise_for_status().json()["items"] == [accepted]
        actor = sender
        assert (await client.get(f"{root}/{dialog_id}/messages")).status_code == 404
