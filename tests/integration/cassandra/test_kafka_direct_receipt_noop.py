from uuid import uuid5, uuid7

import pytest

from app.application.commands.groups.advance_receipt.command import ReceiptKind
from app.application.commands.messaging.advance_receipt_facade import (
    AdvanceReceiptFacadeCommand,
)
from app.application.commands.messaging.send_message_facade import (
    SendMessageFacadeCommand,
)
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.clock import utc_now
from app.domain.value_objects.direct_participants import DirectParticipants
from app.infrastructure.bootstrap.messaging import MessageWrites
from app.infrastructure.messaging.command_execution import CassandraCommandExecution
from app.infrastructure.messaging.kafka_commands import (
    COMMAND_PRODUCER,
    ReceiptEnvelope,
)
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.recovery.receipt_commands import (
    RECEIPT_NAMESPACE,
)
from app.infrastructure.persistence.cassandra.repositories.dialogues import (
    CassandraDirectDialogs,
)
from app.infrastructure.persistence.cassandra.repositories.group_commands import (
    CassandraGroupCommands,
)


@pytest.mark.asyncio
async def test_kafka_direct_noop_has_a_durable_command_result(
    cassandra_session,
) -> None:
    session = AsyncCassandraSession(cassandra_session)
    author, reader = uuid7(), uuid7()
    dialog = DirectDialog.create(
        participants=DirectParticipants.from_user_ids(author, reader)
    )
    await CassandraDirectDialogs(session).create_or_get(dialog)
    writes = MessageWrites(session)
    sent = await writes.send_message(
        SendMessageFacadeCommand(
            dialog_id=dialog.id,
            actor_id=author,
            client_message_id=uuid7(),
            text="Already read",
        )
    )
    message_id = sent.message.id
    await writes.advance_receipt(
        AdvanceReceiptFacadeCommand(
            dialog_id=dialog.id,
            actor_id=reader,
            kind=ReceiptKind.READ,
            through_message_id=message_id,
        )
    )
    receipt = ReceiptEnvelope.model_validate(
        {
            "commandId": str(uuid7()),
            "commandType": "receipt.advance.v1",
            "schemaVersion": 1,
            "issuedAt": utc_now().isoformat(),
            "producer": COMMAND_PRODUCER,
            "correlationId": str(uuid7()),
            "payload": {
                "userId": str(reader),
                "dialogId": str(dialog.id),
                "kind": "READ",
                "throughMessageId": str(message_id),
            },
        }
    )

    await CassandraCommandExecution(session)(receipt)

    key = uuid5(RECEIPT_NAMESPACE, str(receipt.command_id))
    accepted = await CassandraGroupCommands(session).archived_command(dialog.id, key)
    assert accepted is not None
    assert accepted.result == "null"
