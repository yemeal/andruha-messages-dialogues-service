from collections.abc import Awaitable, Callable
from json import dumps
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from app.application.dto.receipts import ReceiptWatermarkDTO
from app.application.events.origin import CommandOrigin
from app.application.exceptions.commands import CommandIntentConflictError
from app.application.ports.dto.outbox import OutboxMessage
from app.infrastructure.persistence.cassandra.recovery.commands import (
    CommandWork,
    recover_projected_result,
)
from app.infrastructure.persistence.cassandra.repositories.group_commands import (
    CassandraGroupCommands,
)

RECEIPT_NAMESPACE = uuid5(NAMESPACE_URL, "andruha:messaging:kafka-receipt")
NOOP_RESULT = "null"


class KafkaReceiptOrigin(CommandOrigin):
    """Идентичность и намерение квитанции из Kafka."""

    intent_hash: str
    reader_id: UUID
    kind: Literal["DELIVERED", "READ"]
    through_message_id: UUID

    @property
    def journal_id(self) -> UUID:
        return uuid5(RECEIPT_NAMESPACE, str(self.command_id))

    @property
    def journal_intent(self) -> str:
        return dumps({"intentHash": self.intent_hash})

    def matches_legacy_event(
        self, event: OutboxMessage, watermark: ReceiptWatermarkDTO
    ) -> bool:
        if event.payload.get("causationId") != str(self.command_id):
            return False
        checkpoint = (
            watermark.read_through
            if self.kind == "READ"
            else watermark.delivered_through
        )
        if (
            event.payload.get("correlationId") != str(self.correlation_id)
            or event.payload["payload"].get("kind", self.kind) != self.kind
            or watermark.user_id != self.reader_id
            or checkpoint is None
            or checkpoint.message_id != self.through_message_id
        ):
            raise CommandIntentConflictError("Legacy receipt intent conflicts")
        return True


async def recover_receipt_result(
    journal: CassandraGroupCommands,
    dialog_id: UUID,
    origin: KafkaReceiptOrigin,
    kinds: tuple[str, ...],
    finish: Callable[[CommandWork], Awaitable[bool | None]],
    matches_legacy: Callable[[str, str], bool],
) -> str | None:
    """Проверяет намерение до восстановления проекции квитанции Kafka."""

    def matches(kind: str, intent: str, _result: str) -> bool:
        if kind not in kinds or intent != origin.journal_intent:
            raise CommandIntentConflictError("Receipt intent conflicts")
        return True

    result = await recover_projected_result(
        journal, dialog_id, origin.journal_id, matches, finish
    )
    if result is not None:
        return result

    return await recover_projected_result(
        journal,
        dialog_id,
        origin.command_id,
        lambda kind, intent, result: kind in kinds and matches_legacy(intent, result),
        finish,
    )
