from uuid import UUID

from pydantic import BaseModel

from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.ports.dto.outbox import OutboxMessage
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.driver.records import storage_boundary
from app.infrastructure.persistence.cassandra.driver.statements import (
    conditional_write,
    serial_read,
)


class CommandRejection(BaseModel, frozen=True):
    intent_hash: str
    code: str
    event: OutboxMessage | None = None


class _ResultRow(BaseModel):
    result: str


class CassandraCommandRejections:
    """Хранит первый постоянный отказ команды Kafka по её идентификатору."""

    def __init__(self, session: AsyncCassandraSession) -> None:
        self._session = session

    @storage_boundary
    async def get(self, command_id: UUID) -> CommandRejection | None:
        page = await self._session.execute(
            serial_read(
                "SELECT result FROM kafka_command_rejections WHERE command_id=%s",
                partition=command_id,
            ),
            (command_id,),
        )
        row = page.one()
        if row is None:
            return None
        return CommandRejection.model_validate_json(
            _ResultRow.model_validate(row, from_attributes=True).result
        )

    @storage_boundary
    async def put_once(
        self, command_id: UUID, rejection: CommandRejection
    ) -> CommandRejection:
        page = await self._session.execute(
            conditional_write(
                "INSERT INTO kafka_command_rejections (command_id, result) "
                "VALUES (%s, %s) IF NOT EXISTS",
                partition=command_id,
            ),
            (command_id, rejection.model_dump_json()),
        )
        if page.was_applied:
            return rejection
        existing = await self.get(command_id)
        if existing is None:
            raise StorageUnavailableError("Broker command rejection is not available")
        return existing
