"""Хранит конверты событий и закрепляет их публикацию за обработчиком на срок аренды."""

from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from uuid import UUID

from cassandra.cluster import Session

from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.ports.dto.outbox import OutboxMessage, OutboxStatus
from app.domain.clock import utc_now
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.driver.records import (
    VersionedRow,
    storage_boundary,
)
from app.infrastructure.persistence.cassandra.driver.statements import (
    DRIVER_ERRORS,
    conditional_write,
    serial_read,
)
from app.infrastructure.persistence.cassandra.limits import (
    WORK_CAPACITY,
    WORK_SCAN_PAGE_SIZE,
)
from app.infrastructure.persistence.cassandra.recovery.work import CassandraWork


def _require_identity(current: OutboxMessage, message: OutboxMessage) -> None:
    if (
        current.payload != message.payload
        or current.topic != message.topic
        or current.key != message.key
        or current.type != message.type
    ):
        raise StorageUnavailableError("Event identity conflicts")


def _work_key(message: OutboxMessage) -> str:
    if message.redrive_count == 0:
        return str(message.id)
    return f"{message.id}:redrive:{message.redrive_count}"


class CassandraOutbox:
    def __init__(
        self,
        session: Session | AsyncCassandraSession,
        *,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.session = (
            session
            if isinstance(session, AsyncCassandraSession)
            else AsyncCassandraSession(session)
        )
        self.work = CassandraWork(self.session, kind="outbox")
        self.clock = clock

    async def _get(self, event_id: UUID) -> tuple[int, OutboxMessage] | None:
        page = await self.session.execute(
            serial_read(
                "SELECT revision, payload FROM message_outbox WHERE event_id=%s",
                partition=event_id,
            ),
            (event_id,),
        )
        row = page.one()
        if row is None:
            return None
        record = VersionedRow.model_validate(row, from_attributes=True)
        return record.revision, OutboxMessage.model_validate_json(record.payload)

    @storage_boundary
    async def get(self, event_id: UUID) -> OutboxMessage | None:
        """Читает сохранённое событие и текущее состояние публикации."""
        record = await self._get(event_id)
        return record[1] if record is not None else None

    async def _ensure(self, message: OutboxMessage) -> tuple[int, OutboxMessage]:
        page = await self.session.execute(
            conditional_write(
                "INSERT INTO message_outbox (event_id, revision, payload) VALUES (%s, 1, %s) IF NOT EXISTS",
                partition=message.id,
            ),
            (message.id, message.model_dump_json()),
        )
        if page.was_applied:
            return 1, message
        record = await self._get(message.id)
        if record is None:
            raise StorageUnavailableError("Outbox insert outcome is unknown")
        _require_identity(record[1], message)
        return record

    async def _cas(self, revision: int, message: OutboxMessage) -> bool:
        try:
            page = await self.session.execute(
                conditional_write(
                    "UPDATE message_outbox SET revision=%s, payload=%s WHERE event_id=%s IF revision=%s",
                    partition=message.id,
                ),
                (revision + 1, message.model_dump_json(), message.id, revision),
            )
            return page.was_applied
        except DRIVER_ERRORS as error:
            record = await self._get(message.id)
            if record is not None and record[1] == message:
                return True
            raise StorageUnavailableError(
                "Outbox transition outcome is unknown"
            ) from error

    @storage_boundary
    async def save_messages(self, messages: tuple[OutboxMessage, ...]) -> None:
        for message in messages:
            record = await self._get(message.id)
            if record is not None:
                _, current = record
                _require_identity(current, message)
                if current.redrive_count > 0 or current.status in (
                    OutboxStatus.SUCCESS,
                    OutboxStatus.QUARANTINED,
                ):
                    continue
            await self.work.enqueue(_work_key(message), message.model_dump_json())
            if record is None:
                await self._ensure(message)

    @storage_boundary
    async def request_redrive(self, event_id: UUID) -> bool:
        """Ставит событие из карантина в очередь с прежним конвертом и новым циклом попыток."""
        record = await self._get(event_id)
        if record is None or record[1].status is not OutboxStatus.QUARANTINED:
            return False
        _, current = record
        request = OutboxMessage.model_validate(
            current.model_dump()
            | {
                "status": OutboxStatus.PENDING,
                "terminal_at": None,
                "available_at": current.terminal_at or current.available_at,
                "attempts": 0,
                "last_error_class": None,
                "redrive_count": current.redrive_count + 1,
            }
        )
        await self.work.enqueue(_work_key(request), request.model_dump_json())
        return True

    @storage_boundary
    async def claim_batch(
        self,
        *,
        owner_token: UUID,
        claimed_at: datetime,
        claim_expires_at: datetime,
        limit: int,
    ) -> list[OutboxMessage]:
        if not 1 <= limit <= WORK_CAPACITY or claim_expires_at <= claimed_at:
            raise ValueError("Invalid outbox claim")
        claimed: list[OutboxMessage] = []
        async for task in self.work.iter_pending(
            limit=WORK_CAPACITY, page_size=min(limit, WORK_SCAN_PAGE_SIZE)
        ):
            original = OutboxMessage.model_validate_json(task.payload)
            record = await self._get(original.id)
            if record is None and original.redrive_count > 0:
                raise StorageUnavailableError("Outbox redrive target is missing")
            revision, current = record or await self._ensure(original)
            _require_identity(current, original)
            if original.redrive_count < current.redrive_count:
                await self.work.remove(_work_key(original), task.payload)
                continue
            if original.redrive_count > current.redrive_count:
                if (
                    current.status is not OutboxStatus.QUARANTINED
                    or original.redrive_count != current.redrive_count + 1
                ):
                    raise StorageUnavailableError(
                        "Outbox redrive state is inconsistent"
                    )
                # Claim проверяет ревизию карантина и одновременно начинает новый цикл.
                current = original
            if current.status in (OutboxStatus.SUCCESS, OutboxStatus.QUARANTINED):
                await self.work.remove(_work_key(original), task.payload)
                continue
            candidate = await self._claim(
                revision,
                current,
                owner_token=owner_token,
                claimed_at=claimed_at,
                claim_expires_at=claim_expires_at,
            )
            if candidate is not None:
                claimed.append(candidate)
            if len(claimed) >= limit:
                break
        return claimed

    @storage_boundary
    async def claim_message(
        self,
        message_id: UUID,
        *,
        owner_token: UUID,
        claimed_at: datetime,
        claim_expires_at: datetime,
    ) -> OutboxMessage | None:
        if claim_expires_at <= claimed_at:
            raise ValueError("Invalid outbox claim")
        record = await self._get(message_id)
        if record is None:
            return None
        return await self._claim(
            *record,
            owner_token=owner_token,
            claimed_at=claimed_at,
            claim_expires_at=claim_expires_at,
        )

    async def _claim(
        self,
        revision: int,
        current: OutboxMessage,
        *,
        owner_token: UUID,
        claimed_at: datetime,
        claim_expires_at: datetime,
    ) -> OutboxMessage | None:
        if (
            current.status in (OutboxStatus.SUCCESS, OutboxStatus.QUARANTINED)
            or current.available_at > claimed_at
            or (
                current.claim_expires_at is not None
                and current.claim_expires_at > claimed_at
            )
        ):
            return None
        candidate = OutboxMessage.model_validate(
            current.model_dump()
            | {
                "status": OutboxStatus.CLAIMED,
                "claim_token": owner_token,
                "claim_expires_at": claim_expires_at,
                "attempts": current.attempts + 1,
                "updated_at": claimed_at,
            }
        )
        if await self._cas(revision, candidate):
            return candidate
        return None

    async def _transition(
        self,
        event_id: UUID,
        owner_token: UUID,
        *,
        now: datetime,
        status: OutboxStatus,
        available_at: datetime | None = None,
        error_class: str | None = None,
    ) -> bool:
        record = await self._get(event_id)
        if record is None:
            return False
        revision, current = record
        if (
            current.status != OutboxStatus.CLAIMED
            or current.claim_token != owner_token
            or current.claim_expires_at is None
            or current.claim_expires_at <= now
        ):
            return False
        terminal = status in (OutboxStatus.SUCCESS, OutboxStatus.QUARANTINED)
        candidate = OutboxMessage.model_validate(
            current.model_dump()
            | {
                "status": status,
                "claim_token": None,
                "claim_expires_at": None,
                "terminal_at": now if terminal else None,
                "updated_at": now,
                "available_at": available_at or current.available_at,
                "last_error_class": error_class,
            }
        )
        applied = await self._cas(revision, candidate)
        if applied and terminal:
            # Terminal status is durable; a later claim scan retries failed hint cleanup.
            with suppress(*DRIVER_ERRORS, StorageUnavailableError):
                await self.work.remove(_work_key(current))
        return applied

    @storage_boundary
    async def finalize_published(
        self, message_id: UUID, *, owner_token: UUID, published_at: datetime
    ) -> bool:
        return await self._transition(
            message_id, owner_token, now=published_at, status=OutboxStatus.SUCCESS
        )

    @storage_boundary
    async def schedule_retry(
        self,
        message_id: UUID,
        *,
        owner_token: UUID,
        available_at: datetime,
        error_class: str = "TransientPublishError",
    ) -> bool:
        return await self._transition(
            message_id,
            owner_token,
            now=self.clock(),
            status=OutboxStatus.PENDING,
            available_at=available_at,
            error_class=error_class,
        )

    @storage_boundary
    async def quarantine(
        self,
        message_id: UUID,
        *,
        owner_token: UUID,
        quarantined_at: datetime,
        error_class: str = "PermanentOutboxPublishError",
    ) -> bool:
        return await self._transition(
            message_id,
            owner_token,
            now=quarantined_at,
            status=OutboxStatus.QUARANTINED,
            error_class=error_class,
        )
