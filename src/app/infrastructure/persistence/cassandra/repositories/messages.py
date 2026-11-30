"""Глобально резервирует ключи отправки и условно принимает сообщения в диалоге."""

import asyncio
from contextlib import suppress
from itertools import batched
from uuid import UUID

from cassandra.cluster import Session
from pydantic import BaseModel, ValidationError

from app.application.events.factory import EventFactory
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import (
    GroupReadConflictError,
    MessageSendConflictError,
)
from app.application.ports.dto.outbox import OutboxMessage
from app.application.ports.persistence.models import GroupSnapshot
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.aggregates.message import Message
from app.domain.aggregates.saved_dialog import SavedDialog
from app.domain.exceptions.groups import NotGroupMemberError
from app.domain.value_objects.message_position import MessagePosition
from app.domain.value_objects.message_send_key import MessageSendKey
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.driver.records import storage_boundary
from app.infrastructure.persistence.cassandra.driver.statements import (
    DRIVER_ERRORS,
    conditional_write,
    serial_read,
)
from app.infrastructure.persistence.cassandra.limits import (
    GROUP_READ_CONCURRENCY,
    MAX_ATTEMPTS,
)
from app.infrastructure.persistence.cassandra.projections.views import (
    CassandraMessageViews,
)
from app.infrastructure.persistence.cassandra.recovery.outbox import CassandraOutbox
from app.infrastructure.persistence.cassandra.recovery.work import CassandraWork
from app.infrastructure.persistence.cassandra.repositories.direct_receipts import (
    CassandraDirectReceipts,
)
from app.infrastructure.persistence.cassandra.repositories.group_commands import (
    dialog_from_state,
)
from app.infrastructure.persistence.cassandra.repositories.group_receipts import (
    CassandraGroupReceipts,
)
from app.infrastructure.persistence.cassandra.repositories.message_acceptance import (
    SendAcceptance,
    pending_messages,
)
from app.infrastructure.persistence.cassandra.repositories.message_changes import (
    CassandraMessageChanges,
)

MAX_SEND_ATTEMPTS = 32
MAX_WORKING_COMMANDS = 256


class _Head(BaseModel):
    command_kind: str | None
    revision: int
    last_position: int
    pending_count: int
    payload: str


class _Reservation(BaseModel):
    payload: str
    acceptance: str | None


class _HistoryHead(BaseModel):
    revision: int
    last_position: int
    pending_count: int


class _Revision(BaseModel):
    revision: int


class _Result(BaseModel):
    result: str


class _Progress(BaseModel):
    last_position: int | None


class _Archive(BaseModel):
    acceptance: str | None


def send_identity(key: MessageSendKey) -> str:
    return f"{key.sender_id}:{key.client_message_id.value}"


def require_same_send(existing: Message, candidate: Message) -> None:
    if candidate.content is None or not existing.matches_send(
        candidate.dialog_id, candidate.send_key, candidate.content
    ):
        raise MessageSendConflictError()


class CassandraMessages:
    def __init__(
        self,
        session: Session | AsyncCassandraSession,
        *,
        timeout_seconds: float = 5,
    ) -> None:
        self.session = (
            session
            if isinstance(session, AsyncCassandraSession)
            else AsyncCassandraSession(session)
        )
        self.timeout = timeout_seconds
        self.views = CassandraMessageViews(self.session)
        self.changes = CassandraMessageChanges(self.views)
        self.outbox = CassandraOutbox(self.session)
        self.direct_receipts = CassandraDirectReceipts(self.views, self.outbox)
        self.group_receipts = CassandraGroupReceipts(self)
        self.work = CassandraWork(self.session, kind="sends")
        self.events = EventFactory()

    async def _head(self, dialog_id: UUID) -> _Head:
        result = await self.session.execute(
            serial_read(
                "SELECT command_kind, revision, last_position, pending_count, payload "
                "FROM canonical_rows WHERE dialog_id=%s AND row_key='state'",
                partition=dialog_id,
            ),
            (dialog_id,),
            timeout=self.timeout,
        )
        row = result.one()
        if row is None:
            raise StorageUnavailableError("Canonical dialog is missing")
        return _Head.model_validate(row, from_attributes=True)

    async def _reservation(self, key: MessageSendKey) -> tuple[Message, bool] | None:
        result = await self.session.execute(
            serial_read(
                "SELECT payload, acceptance FROM message_sends "
                "WHERE sender_id=%s AND client_message_id=%s"
            ),
            (key.sender_id, key.client_message_id.value),
            timeout=self.timeout,
        )
        row = result.one()
        if row is None:
            return None
        record = _Reservation.model_validate(row, from_attributes=True)
        message = Message.model_validate_json(record.payload)
        if message.send_key != key:
            raise StorageUnavailableError("Send reservation identity is inconsistent")
        return message, record.acceptance is not None

    async def _archived(self, key: MessageSendKey) -> SendAcceptance | None:
        page = await self.session.execute(
            serial_read(
                "SELECT acceptance FROM message_sends WHERE sender_id=%s AND client_message_id=%s"
            ),
            (key.sender_id, key.client_message_id.value),
        )
        row = page.one()
        value = (
            _Archive.model_validate(row, from_attributes=True).acceptance
            if row
            else None
        )
        return SendAcceptance.model_validate_json(value) if value else None

    async def _working(self, message: Message) -> SendAcceptance | None:
        result = await self.session.execute(
            serial_read(
                "SELECT result FROM canonical_rows WHERE dialog_id=%s AND row_key=%s",
                partition=message.dialog_id,
            ),
            (message.dialog_id, "send:" + send_identity(message.send_key)),
            timeout=self.timeout,
        )
        row = result.one()
        if row is None:
            return None
        return SendAcceptance.model_validate_json(
            _Result.model_validate(row, from_attributes=True).result
        )

    async def _accepted(self, message: Message) -> SendAcceptance | None:
        return await self._working(message) or await self._archived(message.send_key)

    async def _accept(
        self, reserved: Message, expected_revision: int | None = None
    ) -> Message:
        task_key = send_identity(reserved.send_key)
        if expected_revision is not None:
            task_key = f"{task_key}@{expected_revision}"
        await self.work.enqueue(task_key, reserved.send_key.model_dump_json())
        for _ in range(MAX_SEND_ATTEMPTS):
            head = await self._head(reserved.dialog_id)
            existing = await self._working(reserved) if head.pending_count else None
            existing = existing or await self._archived(reserved.send_key)
            if existing is not None:
                return await self._complete(existing, task_key=task_key)
            dialog = dialog_from_state(head.command_kind, head.payload)
            if expected_revision is not None and head.revision != expected_revision:
                # Make the successor discoverable before retiring this revision.
                # An excluded sender has no authorized successor.
                if isinstance(dialog, GroupDialog) and reserved.sender_id in dialog:
                    await self.work.enqueue(
                        f"{send_identity(reserved.send_key)}@{head.revision}",
                        reserved.send_key.model_dump_json(),
                    )
                await self.work.remove(task_key, reserved.send_key.model_dump_json())
                raise GroupReadConflictError("Group revision changed")
            dialog.require_can_send(reserved.sender_id)
            if head.pending_count >= MAX_WORKING_COMMANDS:
                raise StorageUnavailableError("Canonical recovery backlog is full")
            message = reserved.model_copy(
                update={
                    "position": MessagePosition(
                        dialog_id=reserved.dialog_id, value=head.last_position + 1
                    )
                }
            )
            recipients = (
                (dialog.peer_of(message.sender_id),)
                if isinstance(dialog, DirectDialog)
                else ()
            )
            group_users = (
                tuple(sorted(dialog.members - {message.sender_id}))
                if isinstance(dialog, GroupDialog)
                else None
            )
            template = (
                self.events.create_message_created_batch(
                    message=message,
                    recipient_ids=group_users[:1],
                    correlation_id=message.client_message_id.value,
                    occurred_at=message.created_at,
                )[0]
                if group_users
                else None
            )
            acceptance = SendAcceptance(
                group_recipients=group_users,
                created_template=template,
                message=message,
                events=(
                    self.events.create_message_persisted(
                        message=message,
                        correlation_id=message.client_message_id.value,
                        occurred_at=message.created_at,
                    ),
                    *self.events.create_message_created_batch(
                        message=message,
                        recipient_ids=recipients,
                        correlation_id=message.client_message_id.value,
                        occurred_at=message.created_at,
                    ),
                ),
            )
            try:
                result = await self.session.execute(
                    conditional_write(
                        "BEGIN BATCH "
                        "UPDATE canonical_rows SET revision=%s, last_position=%s, "
                        "pending_count=%s WHERE dialog_id=%s AND row_key='state' "
                        "IF revision=%s; "
                        "INSERT INTO canonical_rows "
                        "(dialog_id, row_key, command_kind, revision, result) "
                        "VALUES (%s, %s, 'send', %s, %s) IF NOT EXISTS; "
                        "APPLY BATCH",
                        partition=message.dialog_id,
                    ),
                    (
                        head.revision + 1,
                        message.position.value,
                        head.pending_count + 1,
                        message.dialog_id,
                        head.revision,
                        message.dialog_id,
                        "send:" + send_identity(message.send_key),
                        head.revision + 1,
                        acceptance.model_dump_json(),
                    ),
                    timeout=self.timeout,
                )
            except DRIVER_ERRORS as error:
                existing = await self._accepted(reserved)
                if existing is not None:
                    return await self._complete(existing, task_key=task_key)
                raise StorageUnavailableError(
                    "Message acceptance outcome is unknown"
                ) from error
            if result.was_applied:
                return await self._complete(acceptance, dialog, task_key=task_key)
        raise StorageUnavailableError("Message acceptance is busy; retry the same send")

    async def _retire(self, accepted: SendAcceptance) -> None:
        message = accepted.message
        for _ in range(MAX_ATTEMPTS):
            head = await self._head(message.dialog_id)
            if not head.pending_count:
                return
            page = await self.session.execute(
                conditional_write(
                    "BEGIN BATCH UPDATE canonical_rows SET revision=%s, pending_count=%s "
                    "WHERE dialog_id=%s AND row_key='state' IF revision=%s; "
                    "DELETE FROM canonical_rows WHERE dialog_id=%s AND row_key=%s "
                    "IF result=%s; APPLY BATCH",
                    partition=message.dialog_id,
                ),
                (
                    head.revision + 1,
                    head.pending_count - 1,
                    message.dialog_id,
                    head.revision,
                    message.dialog_id,
                    "send:" + send_identity(message.send_key),
                    accepted.model_dump_json(),
                ),
            )
            if page.was_applied or await self._working(message) is None:
                return
        raise StorageUnavailableError("Canonical projection retirement is busy")

    async def _deliver(
        self,
        events: tuple[OutboxMessage, ...],
        dialog: DirectDialog | SavedDialog | GroupDialog,
        message: Message,
    ) -> None:
        outcomes = await asyncio.gather(
            *(
                self.views.project_message(
                    UUID(event.key),
                    dialog,
                    message,
                    event_id=event.id,
                    event_type=event.type,
                )
                for event in events
                if not isinstance(dialog, GroupDialog) or UUID(event.key) in dialog
            ),
            return_exceptions=True,
        )
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
        await self.outbox.save_messages(events)

    async def _deliver_group(
        self, accepted: SendAcceptance, dialog: GroupDialog
    ) -> None:
        message = accepted.message
        users = accepted.group_recipients or ()
        key = "send:" + send_identity(message.send_key)
        position = await self.session.execute(
            serial_read(
                "SELECT last_position FROM canonical_rows WHERE dialog_id=%s AND row_key=%s",
                partition=dialog.id,
            ),
            (dialog.id, key),
        )
        if (row := position.one()) is None:
            return
        offset = _Progress.model_validate(row, from_attributes=True).last_position
        for chunk in batched(
            users[offset or 0 :], GROUP_READ_CONCURRENCY, strict=False
        ):
            await self._deliver(
                tuple(accepted.recipient_event(user) for user in chunk), dialog, message
            )
            next_offset = (offset or 0) + len(chunk)
            await self.session.execute(
                conditional_write(
                    "UPDATE canonical_rows SET last_position=%s WHERE dialog_id=%s AND row_key=%s "
                    "IF last_position=%s AND command_kind='send'",
                    partition=dialog.id,
                ),
                (next_offset, dialog.id, key, offset),
            )
            offset = next_offset

    async def _complete(
        self,
        accepted: SendAcceptance,
        dialog: DirectDialog | SavedDialog | GroupDialog | None = None,
        *,
        task_key: str,
    ) -> Message:
        message = accepted.message
        if dialog is None and await self._archived(message.send_key) is None:
            head = await self._head(message.dialog_id)
            dialog = dialog_from_state(head.command_kind, head.payload)
        if dialog is not None:
            await self.views.store_message(message)
            await self._deliver(accepted.events, dialog, message)
            if isinstance(dialog, GroupDialog):
                await self._deliver_group(accepted, dialog)
            page = await self.session.execute(
                conditional_write(
                    "UPDATE message_sends SET acceptance=%s, payload=%s WHERE sender_id=%s AND client_message_id=%s IF acceptance=null"
                ),
                (
                    accepted.model_dump_json(),
                    message.model_dump_json(),
                    message.sender_id,
                    message.client_message_id.value,
                ),
            )
            if (
                not page.was_applied
                and await self._archived(message.send_key) != accepted
            ):
                raise StorageUnavailableError("Send projections were not confirmed")
        await self._retire(accepted)
        await self.work.remove(task_key, message.send_key.model_dump_json())
        return await self._current_send(message)

    async def _current_send(self, message: Message) -> Message:
        current = await self.views.get_message(message.dialog_id, message.id)
        if current is None:
            raise StorageUnavailableError("Accepted message projection is missing")
        return current

    async def get_by_send_key(self, send_key: MessageSendKey) -> Message | None:
        try:
            record = await self._reservation(send_key)
            if record is None or not record[1]:
                return None
            return await self._current_send(record[0])
        except (*DRIVER_ERRORS, ValidationError) as error:
            raise StorageUnavailableError("Send read unavailable") from error

    @storage_boundary
    async def group_send_result(
        self, dialog_id: UUID, key: MessageSendKey
    ) -> Message | None:
        record = await self._reservation(key)
        if record is None:
            return None
        reserved, archived = record
        if reserved.dialog_id != dialog_id:
            raise MessageSendConflictError()
        return await self._current_send(reserved) if archived else None

    async def get_last_position(self, dialog_id: UUID) -> int:
        try:
            return (await self._head(dialog_id)).last_position
        except (*DRIVER_ERRORS, ValidationError) as error:
            raise StorageUnavailableError("Dialog position unavailable") from error

    async def save_message(
        self,
        message: Message,
        *,
        idempotency_key: MessageSendKey,
        expected_revision: int | None = None,
    ) -> Message:
        if message.send_key != idempotency_key:
            raise MessageSendConflictError()
        try:
            applied = False
            with suppress(*DRIVER_ERRORS):
                page = await self.session.execute(
                    conditional_write(
                        "INSERT INTO message_sends (sender_id, client_message_id, payload) "
                        "VALUES (%s, %s, %s) IF NOT EXISTS"
                    ),
                    (
                        idempotency_key.sender_id,
                        idempotency_key.client_message_id.value,
                        message.model_dump_json(),
                    ),
                    timeout=self.timeout,
                )
                applied = page.was_applied
            reserved = message
            if not applied:
                record = await self._reservation(idempotency_key)
                if record is None:
                    raise StorageUnavailableError("Send reservation outcome is unknown")
                reserved, archived = record
                if archived:
                    current = await self._current_send(reserved)
                    require_same_send(current, message)
                    return current
                current = await self.views.get_message(reserved.dialog_id, reserved.id)
                require_same_send(current or reserved, message)
            return await self._accept(reserved, expected_revision)
        except (*DRIVER_ERRORS, ValidationError) as error:
            raise StorageUnavailableError("Message storage unavailable") from error

    async def get_message_by_id(
        self, dialog_id: UUID, message_id: UUID, *, at_revision: int | None = None
    ) -> Message | None:
        return await self.views.get_message(
            dialog_id, message_id, at_revision=at_revision
        )

    @storage_boundary
    async def repair_pending(self, *, limit: int = 32) -> int:
        repaired = await self.views.groups.repair_pending(limit)
        repaired += await self.changes.repair_pending(limit)
        repaired += await self.direct_receipts.repair_pending(limit)
        repaired += await self.group_receipts.repair_pending(limit)
        for task in await self.work.pending(limit=limit):
            key = MessageSendKey.model_validate_json(task.payload)
            record = await self._reservation(key)
            if record is None:
                raise StorageUnavailableError("Recovery reservation is missing")
            reserved, _ = record
            _, separator, revision = task.row_key.partition("@")
            try:
                await self._accept(reserved, int(revision) if separator else None)
            except NotGroupMemberError:
                # Legacy tasks can lack a revision suffix. Revoked membership
                # fences acceptance while the original send key stays reserved.
                await self.work.remove(task.row_key.removeprefix("task:"), task.payload)
            except GroupReadConflictError:
                # Foreground commands retry on the new membership snapshot.
                # A worker can resume only if that membership still permits sending.
                current = await self.views.groups.get_by_id(reserved.dialog_id)
                if current is not None and reserved.sender_id in current.dialog:
                    try:
                        await self._accept(reserved, current.revision)
                    except GroupReadConflictError:
                        continue
            repaired += 1
        return repaired

    @storage_boundary
    async def history(
        self,
        dialog_id: UUID,
        *,
        after: int,
        through: int | None,
        limit: int,
        at_revision: int | None = None,
    ) -> tuple[tuple[Message, ...], int]:
        for _ in range(MAX_ATTEMPTS):
            page = await self.session.execute(
                serial_read(
                    "SELECT revision, last_position, pending_count FROM canonical_rows WHERE dialog_id=%s AND row_key='state'",
                    partition=dialog_id,
                ),
                (dialog_id,),
                timeout=self.timeout,
            )
            if page.one() is None:
                raise StorageUnavailableError("Canonical dialog is missing")
            head = _HistoryHead.model_validate(page.one(), from_attributes=True)
            if at_revision is not None and head.revision != at_revision:
                raise GroupReadConflictError("Dialog revision changed")
            ceiling = (
                head.last_position
                if through is None
                else min(through, head.last_position)
            )
            items = await self.views.history(
                dialog_id, after=after, through=ceiling, limit=limit
            )
            overlay = (
                await pending_messages(self.session, dialog_id)
                if head.pending_count
                else {}
            )
            final = await self.session.execute(
                serial_read(
                    "SELECT revision FROM canonical_rows WHERE dialog_id=%s AND row_key='state'",
                    partition=dialog_id,
                ),
                (dialog_id,),
                timeout=self.timeout,
            )
            if (
                _Revision.model_validate(final.one(), from_attributes=True).revision
                != head.revision
            ):
                if at_revision is not None:
                    raise GroupReadConflictError("Dialog revision changed")
                continue
            by_position: dict[int, Message] = {}
            for item in (*items, *overlay.values()):
                position = item.position.value
                if after < position <= ceiling and (
                    position not in by_position
                    or item.version > by_position[position].version
                ):
                    by_position[position] = item
            return tuple(
                by_position[pos] for pos in sorted(by_position)[:limit]
            ), ceiling
        raise StorageUnavailableError("History snapshot is busy")


class CassandraGroupSends:
    def __init__(self, messages: CassandraMessages) -> None:
        self.messages = messages

    async def get_by_id(self, dialog_id: UUID) -> GroupSnapshot | None:
        return await self.messages.views.groups.get_by_id(dialog_id)

    async def get_sent_message(
        self, dialog_id: UUID, send_key: MessageSendKey, *, at_revision: int
    ) -> Message | None:
        result = await self.messages.group_send_result(dialog_id, send_key)
        snapshot = await self.get_by_id(dialog_id)
        if snapshot is None or snapshot.revision != at_revision:
            raise GroupReadConflictError("Group revision changed")
        return result

    async def try_commit(
        self, expected: GroupSnapshot, mutation: Message | None, *, command_id: UUID
    ) -> bool:
        if mutation is None:
            return await self.messages.views.groups.confirm_revision(
                expected.dialog.id, expected.revision
            )
        try:
            stored = await self.messages.save_message(
                mutation,
                idempotency_key=mutation.send_key,
                expected_revision=expected.revision,
            )
        except GroupReadConflictError:
            return False
        return stored == mutation
