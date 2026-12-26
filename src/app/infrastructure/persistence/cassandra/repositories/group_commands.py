"""Создаёт группы и условно сохраняет изменения состава по их ревизии."""

from collections.abc import Awaitable, Callable
from itertools import batched
from uuid import UUID

from cassandra.cluster import Session
from pydantic import BaseModel, Field, TypeAdapter

from app.application.dto.groups import GroupDialogDTO
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import (
    GroupCreationConflictError,
    GroupMembershipConflictError,
    GroupMetadataConflictError,
    GroupOwnershipConflictError,
    GroupReadConflictError,
)
from app.application.ports.persistence.models import (
    DialogSnapshot,
    GroupCreationAcceptance,
    GroupCreationIntent,
    GroupMembershipAcceptance,
    GroupMembershipIntent,
    GroupMetadataAcceptance,
    GroupMetadataIntent,
    GroupOwnershipAcceptance,
    GroupOwnershipIntent,
    GroupSnapshot,
)
from app.application.ports.persistence.repositories.dialog_lookup import DialogKind
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.aggregates.receipt_watermark import ReceiptWatermark
from app.domain.aggregates.saved_dialog import SavedDialog
from app.domain.value_objects.group_profile import GroupProfile
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.driver.records import storage_boundary
from app.infrastructure.persistence.cassandra.driver.statements import (
    DRIVER_ERRORS,
)
from app.infrastructure.persistence.cassandra.driver.statements import (
    conditional_write as _write,
)
from app.infrastructure.persistence.cassandra.driver.statements import (
    serial_read as _read,
)
from app.infrastructure.persistence.cassandra.limits import (
    GROUP_READ_CONCURRENCY,
    MAX_ATTEMPTS,
)

CREATION_INTENT = TypeAdapter(GroupCreationIntent)
MEMBERSHIP_INTENT = TypeAdapter(GroupMembershipIntent)
METADATA_INTENT = TypeAdapter(GroupMetadataIntent)
OWNERSHIP_INTENT = TypeAdapter(GroupOwnershipIntent)
MAX_WORKING_COMMANDS = 256
_CREATION_FANOUT_ROW = "checkpoint:group-create"


def watermark_key(reader_id: UUID) -> str:
    return f"watermark:{reader_id}"


class _SnapshotRow(BaseModel):
    command_kind: str | None
    revision: int
    last_position: int
    payload: str


class _GroupRow(BaseModel):
    row_key: str
    payload: str


class _GroupRevision(BaseModel):
    revision: int
    pending_count: int
    has_archived: bool | None


class _DialogKindRow(BaseModel):
    command_kind: DialogKind | None


class _FanoutProgress(BaseModel):
    revision: int
    last_position: int | None


class _RowKey(BaseModel):
    row_key: str


class _Head(BaseModel):
    command_kind: str | None = Field(default=None)
    revision: int = Field(ge=1)
    last_position: int = Field(ge=0)
    pending_count: int = Field(ge=0)
    payload: str
    intent: str
    result: str


class _Acceptance(BaseModel):
    command_kind: str
    revision: int
    intent: str
    result: str


def dialog_from_state(
    kind: str | None, payload: str
) -> DirectDialog | SavedDialog | GroupDialog:
    if kind == "DIRECT":
        return DirectDialog.model_validate_json(payload)
    if kind == "SAVED":
        return SavedDialog.model_validate_json(payload)
    if kind in (None, "GROUP"):
        return GroupDialog.model_validate_json(payload)
    raise StorageUnavailableError("Unknown canonical dialog kind")


class CassandraGroupCommands:
    def __init__(
        self,
        session: Session | AsyncCassandraSession,
        *,
        timeout_seconds: float = 5,
        max_working_commands: int = MAX_WORKING_COMMANDS,
    ) -> None:
        if max_working_commands < 1:
            raise ValueError("Canonical working-command limit must be positive")
        self._session = (
            session
            if isinstance(session, AsyncCassandraSession)
            else AsyncCassandraSession(session)
        )
        self._timeout = timeout_seconds
        self._max_working_commands = max_working_commands

    async def _head(self, dialog_id: UUID) -> _Head | None:
        result = await self._session.execute(
            _read(
                "SELECT command_kind, revision, last_position, pending_count, payload, intent, result "
                "FROM canonical_rows WHERE dialog_id=%s AND row_key='state'",
                partition=dialog_id,
            ),
            (dialog_id,),
            timeout=self._timeout,
        )
        row = result.one()
        return (
            _Head.model_validate(row, from_attributes=True) if row is not None else None
        )

    async def working_command(
        self, dialog_id: UUID, command_id: UUID
    ) -> _Acceptance | None:
        result = await self._session.execute(
            _read(
                "SELECT command_kind, revision, intent, result FROM canonical_rows "
                "WHERE dialog_id=%s AND row_key=%s",
                partition=dialog_id,
            ),
            (dialog_id, "command:" + str(command_id)),
            timeout=self._timeout,
        )
        row = result.one()
        return (
            _Acceptance.model_validate(row, from_attributes=True)
            if row is not None
            else None
        )

    @storage_boundary
    async def confirm_revision(self, dialog_id: UUID, revision: int) -> bool:
        page = await self._session.execute(
            _write(
                "UPDATE canonical_rows SET revision=%s WHERE dialog_id=%s "
                "AND row_key='state' IF revision=%s",
                partition=dialog_id,
            ),
            (revision, dialog_id, revision),
            timeout=self._timeout,
        )
        return page.was_applied

    @storage_boundary
    async def get_dialog_kind(self, dialog_id: UUID) -> DialogKind | None:
        page = await self._session.execute(
            _read(
                "SELECT command_kind FROM canonical_rows WHERE dialog_id=%s "
                "AND row_key='state'",
                partition=dialog_id,
            ),
            (dialog_id,),
            timeout=self._timeout,
        )
        row = page.one()
        if row is None:
            return None
        kind = _DialogKindRow.model_validate(row, from_attributes=True).command_kind
        return kind or DialogKind.GROUP

    async def revision(self, dialog_id: UUID) -> _GroupRevision | None:
        page = await self._session.execute(
            _read(
                "SELECT revision, pending_count, has_archived FROM canonical_rows WHERE dialog_id=%s AND row_key='state'",
                partition=dialog_id,
            ),
            (dialog_id,),
            timeout=self._timeout,
        )
        row = page.one()
        return (
            _GroupRevision.model_validate(row, from_attributes=True)
            if row is not None
            else None
        )

    async def _archived(self, dialog_id: UUID, command_id: UUID) -> _Acceptance | None:
        page = await self._session.execute(
            _read(
                "SELECT revision, command_kind, intent, result FROM group_command_archive WHERE dialog_id=%s AND command_id=%s"
            ),
            (dialog_id, command_id),
            timeout=self._timeout,
        )
        row = page.one()
        return (
            _Acceptance.model_validate(row, from_attributes=True)
            if row is not None
            else None
        )

    @storage_boundary
    async def archived_command(
        self, dialog_id: UUID, command_id: UUID
    ) -> _Acceptance | None:
        """Читает результат команды после завершения её обязательных проекций."""
        return await self._archived(dialog_id, command_id)

    async def archive_command(
        self, dialog_id: UUID, head: _GroupRevision, key: str, record: _Acceptance
    ) -> bool:
        command_id = UUID(key.removeprefix("command:"))
        archived = await self._session.execute(
            _write(
                "INSERT INTO group_command_archive (dialog_id, command_id, revision, command_kind, intent, result) "
                "VALUES (%s, %s, %s, %s, %s, %s) IF NOT EXISTS"
            ),
            (
                dialog_id,
                command_id,
                record.revision,
                record.command_kind,
                record.intent,
                record.result,
            ),
            timeout=self._timeout,
        )
        if (
            not archived.was_applied
            and await self._archived(dialog_id, command_id) != record
        ):
            raise StorageUnavailableError("Conflicting group command archive")
        # A failed CAS leaves both copies readable. The caller reloads the group.
        retired = await self._session.execute(
            _write(
                "BEGIN BATCH UPDATE canonical_rows SET revision=%s, pending_count=%s, has_archived=true "
                "WHERE dialog_id=%s AND row_key='state' IF revision=%s; "
                "DELETE FROM canonical_rows WHERE dialog_id=%s AND row_key=%s IF revision=%s; APPLY BATCH",
                partition=dialog_id,
            ),
            (
                head.revision + 1,
                head.pending_count - 1,
                dialog_id,
                head.revision,
                dialog_id,
                key,
                record.revision,
            ),
            timeout=self._timeout,
        )

        return retired.was_applied

    @storage_boundary
    async def publish_in_batches(
        self,
        dialog_id: UUID,
        command_id: UUID,
        recipients: tuple[UUID, ...],
        publish: Callable[[tuple[UUID, ...]], Awaitable[None]],
        *,
        tracked: bool = True,
    ) -> None:
        if not tracked:
            # Old archives may still have projection work with no checkpoint row.
            for batch in batched(recipients, GROUP_READ_CONCURRENCY, strict=False):
                await publish(batch)
            return
        await self._publish_tracked_batches(
            dialog_id, "command:" + str(command_id), recipients, publish
        )

    @storage_boundary
    async def publish_creation_in_batches(
        self,
        dialog_id: UUID,
        recipients: tuple[UUID, ...],
        publish: Callable[[tuple[UUID, ...]], Awaitable[None]],
    ) -> None:
        await self._publish_tracked_batches(
            dialog_id, _CREATION_FANOUT_ROW, recipients, publish
        )

    async def _publish_tracked_batches(
        self,
        dialog_id: UUID,
        row_key: str,
        recipients: tuple[UUID, ...],
        publish: Callable[[tuple[UUID, ...]], Awaitable[None]],
    ) -> None:
        if not recipients:
            return

        for _ in range(MAX_ATTEMPTS):
            page = await self._session.execute(
                _read(
                    "SELECT revision, last_position FROM canonical_rows "
                    "WHERE dialog_id=%s AND row_key=%s",
                    partition=dialog_id,
                ),
                (dialog_id, row_key),
                timeout=self._timeout,
            )
            row = page.one()
            if row is None:
                if row_key != _CREATION_FANOUT_ROW:
                    return
                initialized = await self._session.execute(
                    _write(
                        "INSERT INTO canonical_rows (dialog_id, row_key, revision, last_position) "
                        "VALUES (%s, %s, 1, 0) IF NOT EXISTS",
                        partition=dialog_id,
                    ),
                    (dialog_id, row_key),
                    timeout=self._timeout,
                )
                if not initialized.was_applied:
                    continue
                progress = _FanoutProgress(revision=1, last_position=0)
            else:
                progress = _FanoutProgress.model_validate(row, from_attributes=True)
            offset = progress.last_position
            for batch in batched(
                recipients[offset or 0 :], GROUP_READ_CONCURRENCY, strict=False
            ):
                await publish(batch)
                next_offset = (offset or 0) + len(batch)
                saved = await self._session.execute(
                    _write(
                        "UPDATE canonical_rows SET last_position=%s "
                        "WHERE dialog_id=%s AND row_key=%s IF revision=%s AND last_position=%s",
                        partition=dialog_id,
                    ),
                    (next_offset, dialog_id, row_key, progress.revision, offset),
                    timeout=self._timeout,
                )
                if not saved.was_applied:
                    break
                offset = next_offset
            else:
                return
        raise StorageUnavailableError("Fan-out checkpoint is busy")

    async def get_dialog_snapshot(self, dialog_id: UUID) -> DialogSnapshot | None:
        try:
            page = await self._session.execute(
                _read(
                    "SELECT row_key, command_kind, revision, last_position, payload "
                    "FROM canonical_rows WHERE dialog_id=%s AND row_key IN ('state', 'group:profile')",
                    partition=dialog_id,
                ),
                (dialog_id,),
                timeout=self._timeout,
            )
        except DRIVER_ERRORS as error:
            raise StorageUnavailableError(
                "Canonical dialog read unavailable"
            ) from error
        rows = {
            _GroupRow.model_validate(item, from_attributes=True).row_key: item
            for item in page.current_rows
        }
        if (row := rows.get("state")) is None:
            return None
        head = _SnapshotRow.model_validate(row, from_attributes=True)
        dialog = dialog_from_state(head.command_kind, head.payload)
        if (
            isinstance(dialog, GroupDialog)
            and (extra := rows.get("group:profile")) is not None
        ):
            data = _GroupRow.model_validate(extra, from_attributes=True)
            profile = GroupProfile.model_validate_json(data.payload)
            dialog = dialog.model_copy(update={"profile": profile})
        return DialogSnapshot(
            dialog=dialog,
            revision=head.revision,
            last_position=head.last_position,
        )

    async def get_by_id(self, dialog_id: UUID) -> GroupSnapshot | None:
        snapshot = await self.get_dialog_snapshot(dialog_id)
        if snapshot is None or not isinstance(snapshot.dialog, GroupDialog):
            return None
        return GroupSnapshot(
            dialog=snapshot.dialog,
            revision=snapshot.revision,
            last_position=snapshot.last_position,
        )

    async def get_creation_result(
        self, command_id: UUID
    ) -> GroupCreationAcceptance | None:
        try:
            head = await self._head(command_id)
        except DRIVER_ERRORS as error:
            raise StorageUnavailableError(
                "Group creation result unavailable"
            ) from error
        if head is None:
            return None
        if head.command_kind not in (None, "GROUP"):
            raise GroupCreationConflictError(
                "Creation operation belongs to another dialog kind"
            )
        return GroupCreationAcceptance(
            intent=CREATION_INTENT.validate_json(head.intent),
            result=GroupDialogDTO.model_validate_json(head.result),
        )

    async def create_or_get_group(
        self, group: GroupDialog, *, command_id: UUID, intent: GroupCreationIntent
    ) -> GroupCreationAcceptance:
        if group.id != command_id:
            raise ValueError("Group ID must equal the stable creation operation ID")
        candidate_result = GroupDialogDTO.from_domain(group)
        try:
            result = await self._session.execute(
                _write(
                    "INSERT INTO canonical_rows "
                    "(dialog_id, row_key, revision, last_position, pending_count, payload, intent, result, command_kind) "
                    "VALUES (%s, 'state', 1, 0, 0, %s, %s, %s, 'GROUP') IF NOT EXISTS",
                    partition=group.id,
                ),
                (
                    group.id,
                    group.model_dump_json(),
                    CREATION_INTENT.dump_json(intent).decode(),
                    candidate_result.model_dump_json(),
                ),
                timeout=self._timeout,
            )
        except DRIVER_ERRORS as error:
            accepted = await self.get_creation_result(command_id)
            if accepted is None:
                raise StorageUnavailableError(
                    "Group creation outcome is unknown"
                ) from error
            return accepted
        if result.was_applied:
            return GroupCreationAcceptance(intent=intent, result=candidate_result)
        accepted = await self.get_creation_result(command_id)
        if accepted is None:
            raise StorageUnavailableError("Group creation was not confirmed")
        return accepted

    async def command_at_revision(
        self, dialog_id: UUID, command_id: UUID, at_revision: int
    ) -> _Acceptance | None:
        async def read_confirmed() -> _Acceptance | None:
            page = await self._session.execute(
                _read(
                    "SELECT row_key, revision, pending_count, has_archived, command_kind, intent, result "
                    "FROM canonical_rows WHERE dialog_id=%s AND row_key IN ('state', %s)",
                    partition=dialog_id,
                ),
                (dialog_id, "command:" + str(command_id)),
                timeout=self._timeout,
            )
            head = None
            record = None
            for row in page.current_rows:
                if _RowKey.model_validate(row, from_attributes=True).row_key == "state":
                    head = _GroupRevision.model_validate(row, from_attributes=True)
                else:
                    record = _Acceptance.model_validate(row, from_attributes=True)
            if head is None or head.revision != at_revision:
                raise GroupReadConflictError("Group revision changed")
            if record is None and head.has_archived:
                record = await self._archived(dialog_id, command_id)
                current = await self.revision(dialog_id)
                if current is None or current.revision != at_revision:
                    raise GroupReadConflictError("Group revision changed")
            return record

        try:
            return await read_confirmed()
        except DRIVER_ERRORS as error:
            raise StorageUnavailableError("Group command read unavailable") from error

    async def get_membership_result(
        self, dialog_id: UUID, command_id: UUID, *, at_revision: int
    ) -> GroupMembershipAcceptance | None:
        accepted = await self.command_at_revision(dialog_id, command_id, at_revision)
        if accepted is None:
            return None
        if accepted.command_kind != "membership":
            raise GroupMembershipConflictError("Command kind conflicts")
        return GroupMembershipAcceptance(
            intent=MEMBERSHIP_INTENT.validate_json(accepted.intent),
            result=GroupDialogDTO.model_validate_json(accepted.result),
        )

    async def try_commit_membership(
        self,
        expected: GroupSnapshot,
        candidate: GroupDialog,
        *,
        command_id: UUID,
        intent: GroupMembershipIntent,
    ) -> bool:
        return await self._commit_change(
            expected,
            candidate,
            command_id,
            "membership",
            MEMBERSHIP_INTENT.dump_json(intent).decode(),
        )

    async def get_metadata_result(
        self, dialog_id: UUID, command_id: UUID, *, at_revision: int
    ) -> GroupMetadataAcceptance | None:
        accepted = await self.command_at_revision(dialog_id, command_id, at_revision)
        if accepted is None:
            return None
        if accepted.command_kind != "metadata":
            raise GroupMetadataConflictError("Command kind conflicts")
        return GroupMetadataAcceptance(
            intent=METADATA_INTENT.validate_json(accepted.intent),
            result=GroupDialogDTO.model_validate_json(accepted.result),
        )

    async def try_commit_metadata(
        self,
        expected: GroupSnapshot,
        candidate: GroupDialog,
        *,
        command_id: UUID,
        intent: GroupMetadataIntent,
    ) -> bool:
        return await self._commit_change(
            expected,
            candidate,
            command_id,
            "metadata",
            METADATA_INTENT.dump_json(intent).decode(),
        )

    async def get_ownership_result(
        self, dialog_id: UUID, command_id: UUID, *, at_revision: int
    ) -> GroupOwnershipAcceptance | None:
        accepted = await self.command_at_revision(dialog_id, command_id, at_revision)
        if accepted is None:
            return None
        if accepted.command_kind != "ownership":
            raise GroupOwnershipConflictError("Command kind conflicts")
        return GroupOwnershipAcceptance(
            intent=OWNERSHIP_INTENT.validate_json(accepted.intent),
            result=GroupDialogDTO.model_validate_json(accepted.result),
        )

    async def try_commit_ownership(
        self,
        expected: GroupSnapshot,
        candidate: GroupDialog,
        *,
        command_id: UUID,
        intent: GroupOwnershipIntent,
    ) -> bool:
        return await self._commit_change(
            expected,
            candidate,
            command_id,
            "ownership",
            OWNERSHIP_INTENT.dump_json(intent).decode(),
        )

    async def _commit_change(
        self,
        expected: GroupSnapshot,
        candidate: GroupDialog,
        command_id: UUID,
        kind: str,
        intent_json: str,
    ) -> bool:
        return await self.commit_command(
            expected.dialog.id,
            expected.revision,
            command_id,
            kind,
            intent_json,
            GroupDialogDTO.from_domain(candidate).model_dump_json(exclude={"profile"}),
            dialog_payload=candidate.model_dump_json(exclude={"profile"}),
            profile_payload=candidate.profile.model_dump_json()
            if expected.dialog.profile != candidate.profile
            else None,
        )

    async def commit_command(
        self,
        dialog_id: UUID,
        revision: int,
        command_id: UUID,
        kind: str,
        intent_json: str,
        result_json: str,
        *,
        dialog_payload: str | None = None,
        profile_payload: str | None = None,
        watermark: ReceiptWatermark | None = None,
        expected_watermark_version: int = 0,
    ) -> bool:
        async def commit() -> bool:
            head = await self._admission_head(dialog_id, revision)
            if head is None:
                return False
            if (
                head.has_archived
                and await self._archived(dialog_id, command_id) is not None
            ):
                return False
            payload_assignment = ", payload=%s" if dialog_payload is not None else ""
            payload_args = (dialog_payload,) if dialog_payload is not None else ()
            # Отдельная строка в той же партиции оставляет прежний JSON state
            # читаемым для предыдущей версии приложения при откате.
            profile_statement = ""
            profile_args: tuple[object, ...] = ()
            if profile_payload is not None:
                profile_statement = (
                    "UPDATE canonical_rows SET payload=%s "
                    "WHERE dialog_id=%s AND row_key='group:profile'; "
                )
                profile_args = (profile_payload, dialog_id)
            watermark_statement = ""
            watermark_args: tuple[object, ...] = ()
            if watermark is not None:
                row_key = watermark_key(watermark.user_id)
                payload = watermark.model_dump_json()
                if expected_watermark_version == 0:
                    watermark_statement = (
                        "INSERT INTO canonical_rows (dialog_id, row_key, revision, payload, result) "
                        "VALUES (%s, %s, %s, %s, %s) IF NOT EXISTS; "
                    )
                    watermark_args = (
                        dialog_id,
                        row_key,
                        watermark.version,
                        payload,
                        str(command_id),
                    )
                else:
                    watermark_statement = (
                        "UPDATE canonical_rows SET revision=%s, payload=%s, result=%s "
                        "WHERE dialog_id=%s AND row_key=%s IF revision=%s; "
                    )
                    watermark_args = (
                        watermark.version,
                        payload,
                        str(command_id),
                        dialog_id,
                        row_key,
                        expected_watermark_version,
                    )
            result = await self._session.execute(
                _write(
                    "BEGIN BATCH "
                    f"UPDATE canonical_rows SET revision=%s{payload_assignment}, pending_count=%s "
                    "WHERE dialog_id=%s AND row_key='state' IF revision=%s; "
                    "INSERT INTO canonical_rows "
                    "(dialog_id, row_key, command_kind, revision, intent, result) "
                    "VALUES (%s, %s, %s, %s, %s, %s) IF NOT EXISTS; "
                    f"{watermark_statement}"
                    f"{profile_statement}"
                    "APPLY BATCH",
                    partition=dialog_id,
                ),
                (
                    revision + 1,
                    *payload_args,
                    head.pending_count + 1,
                    dialog_id,
                    revision,
                    dialog_id,
                    "command:" + str(command_id),
                    kind,
                    revision + 1,
                    intent_json,
                    result_json,
                    *watermark_args,
                    *profile_args,
                ),
                timeout=self._timeout,
            )
            return result.was_applied

        try:
            return await commit()
        except DRIVER_ERRORS as error:
            try:
                accepted = await self.working_command(
                    dialog_id, command_id
                ) or await self._archived(dialog_id, command_id)
            except DRIVER_ERRORS:
                raise StorageUnavailableError(
                    "Command commit outcome is unknown"
                ) from error
            if accepted is None:
                raise StorageUnavailableError(
                    "Command commit outcome is unknown"
                ) from error
            return (
                accepted.command_kind == kind
                and accepted.intent == intent_json
                and accepted.result == result_json
            )

    async def _admission_head(
        self, dialog_id: UUID, revision: int
    ) -> _GroupRevision | None:
        head = await self.revision(dialog_id)
        if head is None or head.revision != revision:
            return None
        if head.pending_count >= self._max_working_commands:
            raise StorageUnavailableError("Canonical recovery backlog is full")
        return head
