"""Position-bucketed history and a repairable, sequenced journal per user."""

import asyncio
from itertools import batched
from uuid import UUID

from cassandra.cluster import Session

from app.application.dto.groups import GroupDialogDTO
from app.application.dto.messages import (
    MessageDTO,
    MessageSnapshotDTO,
    message_snapshot,
)
from app.application.dto.reading import DialogBatch, DialogSummary, SyncBatch, SyncEntry
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import GroupReadConflictError
from app.application.ports.persistence.models import GroupSnapshot
from app.application.ports.projections.dialogues import GroupDepartureEvent
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.aggregates.message import Message
from app.domain.aggregates.saved_dialog import SavedDialog
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.driver.records import (
    PayloadRow,
    storage_boundary,
)
from app.infrastructure.persistence.cassandra.driver.statements import (
    conditional_write,
    quorum,
    serial_read,
)
from app.infrastructure.persistence.cassandra.limits import (
    BUCKET_SIZE,
    GROUP_READ_CONCURRENCY,
    MAX_ATTEMPTS,
    MAX_PAGE_SIZE,
)
from app.infrastructure.persistence.cassandra.projections.journal import (
    Dialog,
    DialogChange,
    RemovalNotice,
    UserProjectionJournal,
)
from app.infrastructure.persistence.cassandra.recovery.groups import (
    RecoverableGroupCommands,
)
from app.infrastructure.persistence.cassandra.repositories.message_changes import (
    pending_message_changes,
)


class CassandraMessageViews:
    def __init__(self, session: Session | AsyncCassandraSession) -> None:
        self.session = (
            session
            if isinstance(session, AsyncCassandraSession)
            else AsyncCassandraSession(session)
        )
        self.journal = UserProjectionJournal(self.session)
        self.groups = RecoverableGroupCommands(self)

    @storage_boundary
    async def ensure_removal_notice(
        self,
        user_id: UUID,
        dialog_id: UUID,
        command_id: UUID,
        event: GroupDepartureEvent,
    ) -> None:
        await self.journal.append(
            user_id,
            RemovalNotice(
                dialog_id=dialog_id, command_id=command_id, sequence=0, event_type=event
            ),
        )

    @storage_boundary
    async def ensure_for_user(
        self, user_id: UUID, dialog: DirectDialog | SavedDialog | GroupDialog
    ) -> None:
        dialog.require_can_read(user_id)
        # Keep only a reference in each member's partition. Membership is
        # resolved from the current group before a card is returned.
        group = isinstance(dialog, GroupDialog)
        card = (
            DialogSummary(
                id=dialog.id,
                kind="GROUP",
                participant_ids=(),
                created_at=dialog.created_at,
            )
            if isinstance(dialog, GroupDialog)
            else dialog
        )
        await self.journal.append(
            user_id,
            DialogChange(
                key="dialog:" + str(dialog.id),
                sequence=0,
                dialog=card,
                event_id=dialog.id,
                event_type="group.created" if group else "dialog.created",
            ),
        )

    @storage_boundary
    async def project_message(
        self,
        user_id: UUID,
        dialog: Dialog | GroupDialog,
        message: Message,
        *,
        event_id: UUID,
        event_type: str,
    ) -> None:
        dialog.require_can_read(user_id)
        ordinal = await self.journal.dialog_ordinal(user_id, dialog.id)
        if ordinal is None:
            await self.ensure_for_user(user_id, dialog)
        await self.journal.append(
            user_id,
            DialogChange(
                key=str(event_id),
                sequence=0,
                dialog=DialogSummary(
                    id=dialog.id,
                    kind="GROUP",
                    participant_ids=(),
                    created_at=dialog.created_at,
                )
                if isinstance(dialog, GroupDialog)
                else dialog,
                event_id=event_id,
                event_type=event_type,
                message=message,
                card_ordinal=ordinal,
            ),
        )

    @storage_boundary
    async def store_message(self, message: Message) -> None:
        payload = message.model_dump_json()
        await self.session.execute(
            conditional_write(
                "INSERT INTO message_history (dialog_id, bucket, position, payload) VALUES (%s, %s, %s, %s) IF NOT EXISTS"
            ),
            (
                message.dialog_id,
                (message.position.value - 1) // BUCKET_SIZE,
                message.position.value,
                payload,
            ),
        )
        await self.session.execute(
            conditional_write(
                "INSERT INTO message_lookup (dialog_id, message_id, payload) VALUES (%s, %s, %s) IF NOT EXISTS"
            ),
            (message.dialog_id, message.id, payload),
        )

    @storage_boundary
    async def store_message_update(self, message: Message) -> None:
        position = message.position.value
        await self._store_current(
            message,
            "message_history",
            ("dialog_id", "bucket", "position"),
            (message.dialog_id, (position - 1) // BUCKET_SIZE, position),
        )
        await self._store_current(
            message,
            "message_lookup",
            ("dialog_id", "message_id"),
            (message.dialog_id, message.id),
        )

    async def _store_current(
        self,
        message: Message,
        table: str,
        columns: tuple[str, ...],
        key: tuple[UUID | int, ...],
    ) -> None:
        where = " AND ".join(f"{column}=%s" for column in columns)
        placeholders = ", ".join(["%s"] * (len(columns) + 1))
        payload = message.model_dump_json()
        for _ in range(MAX_ATTEMPTS):
            current = await self.session.execute(
                serial_read(f"SELECT payload FROM {table} WHERE {where}"), key
            )
            if (row := current.one()) is None:
                saved = await self.session.execute(
                    conditional_write(
                        f"INSERT INTO {table} ({', '.join(columns)}, payload) "
                        f"VALUES ({placeholders}) IF NOT EXISTS"
                    ),
                    (*key, payload),
                )
            else:
                previous = PayloadRow.model_validate(row, from_attributes=True).payload
                stored = Message.model_validate_json(previous)
                if stored.id != message.id:
                    raise StorageUnavailableError("Message projection identity changed")
                if stored.is_deleted or stored.version >= message.version:
                    return
                saved = await self.session.execute(
                    conditional_write(
                        f"UPDATE {table} SET payload=%s WHERE {where} IF payload=%s"
                    ),
                    (payload, *key, previous),
                )
            if saved.was_applied:
                return
        raise StorageUnavailableError("Message projection is busy")

    async def _lookup(self, dialog_id: UUID, message_id: UUID) -> Message | None:
        page = await self.session.execute(
            serial_read(
                "SELECT payload FROM message_lookup WHERE dialog_id=%s AND message_id=%s"
            ),
            (dialog_id, message_id),
        )
        row = page.one()
        return (
            Message.model_validate_json(
                PayloadRow.model_validate(row, from_attributes=True).payload
            )
            if row
            else None
        )

    @storage_boundary
    async def get_message(
        self, dialog_id: UUID, message_id: UUID, *, at_revision: int | None = None
    ) -> Message | None:
        message, _ = await self._read_current_message(
            dialog_id, message_id, at_revision=at_revision
        )
        return message

    async def _read_current_message(
        self, dialog_id: UUID, message_id: UUID, *, at_revision: int | None = None
    ) -> tuple[Message | None, bool]:
        for _ in range(MAX_ATTEMPTS):
            head = await self.groups.revision(dialog_id)
            if at_revision is not None and (
                head is None or head.revision != at_revision
            ):
                raise GroupReadConflictError("Dialog revision changed")
            if head is None:
                return None, False
            projected = await self._lookup(dialog_id, message_id)
            pending = (
                (await pending_message_changes(self.session, dialog_id)).get(message_id)
                if head.pending_count
                else None
            )
            current = await self.groups.revision(dialog_id)
            if current is not None and current.revision == head.revision:
                if pending and (
                    projected is None or pending.version >= projected.version
                ):
                    return pending, True
                return projected, False
            if at_revision is not None:
                raise GroupReadConflictError("Dialog revision changed")
        raise StorageUnavailableError("Message snapshot is busy")

    @storage_boundary
    async def get_dialog(self, user_id: UUID, dialog_id: UUID) -> DialogSummary | None:
        ordinal = await self.journal.dialog_ordinal(user_id, dialog_id)
        if ordinal is None:
            return None
        page = await self.session.execute(
            serial_read(
                "SELECT payload FROM user_dialogs WHERE user_id=%s AND bucket=%s AND ordinal=%s"
            ),
            (user_id, (ordinal - 1) // BUCKET_SIZE, ordinal),
        )
        row = page.one()
        if row is None:
            return None
        card = DialogSummary.model_validate_json(
            PayloadRow.model_validate(row, from_attributes=True).payload
        )
        snapshot = (
            await self.groups.get_by_id(card.id) if card.kind == "GROUP" else None
        )
        return await self._visible_card(user_id, card, snapshot)

    async def _group_snapshots(
        self, ids: list[UUID]
    ) -> dict[UUID, GroupSnapshot | None]:
        snapshots = {}
        for batch in batched(dict.fromkeys(ids), GROUP_READ_CONCURRENCY, strict=False):
            values = await asyncio.gather(
                *(self.groups.get_by_id(group_id) for group_id in batch)
            )
            snapshots.update(zip(batch, values, strict=True))
        return snapshots

    async def _visible_card(
        self, user_id: UUID, card: DialogSummary, snapshot: GroupSnapshot | None
    ) -> DialogSummary | None:
        if card.kind != "GROUP":
            return await self._current_preview(card)
        if snapshot and user_id in snapshot.dialog:
            last_message = card.last_message
            if snapshot.last_position > card.last_position:
                latest = await self.history(
                    card.id,
                    after=snapshot.last_position - 1,
                    through=snapshot.last_position,
                    limit=1,
                )
                if latest:
                    last_message = message_snapshot(latest[0])
            group = GroupDialogDTO.from_domain(snapshot.dialog)
            refreshed = await self._current_preview(
                DialogSummary(
                    id=card.id,
                    kind="GROUP",
                    participant_ids=group.members,
                    group=group,
                    created_at=card.created_at,
                    last_position=last_message.position
                    if last_message
                    else card.last_position,
                    last_message=last_message,
                )
            )
            current = await self.groups.get_by_id(card.id)
            if current is not None and user_id in current.dialog:
                group = GroupDialogDTO.from_domain(current.dialog)
                return refreshed.model_copy(
                    update={"group": group, "participant_ids": group.members}
                )
        return None

    async def _current_preview(self, card: DialogSummary) -> DialogSummary:
        if card.last_message is None:
            return card
        current = await self.get_message(card.id, card.last_message.id)
        if current is None:
            raise StorageUnavailableError("Dialog preview is missing")
        if current.version <= card.last_message.version:
            return card
        return card.model_copy(update={"last_message": message_snapshot(current)})

    @storage_boundary
    async def history(
        self, dialog_id: UUID, *, after: int, through: int, limit: int
    ) -> tuple[Message, ...]:
        if not 1 <= limit <= MAX_PAGE_SIZE or after < 0 or through < after:
            raise ValueError("Invalid history range")
        items: list[Message] = []
        position = after + 1
        while position <= through and len(items) < limit:
            bucket = (position - 1) // BUCKET_SIZE
            end = min(through, (bucket + 1) * BUCKET_SIZE)
            page = await self.session.execute(
                serial_read(
                    "SELECT payload FROM message_history WHERE dialog_id=%s AND bucket=%s AND position >= %s AND position <= %s LIMIT %s"
                ),
                (dialog_id, bucket, position, end, limit - len(items)),
            )
            items.extend(
                Message.model_validate_json(
                    PayloadRow.model_validate(row, from_attributes=True).payload
                )
                for row in page.current_rows
            )
            position = end + 1
        return tuple(items)

    @storage_boundary
    async def sync(
        self,
        user_id: UUID,
        *,
        after: int,
        through: int | None,
        limit: int,
        include_groups: bool = False,
    ) -> SyncBatch:
        published, _ = await self.journal.bounds(user_id)
        ceiling = published if through is None else min(through, published)
        if not 1 <= limit <= MAX_PAGE_SIZE or not 0 <= after <= ceiling:
            raise ValueError("Invalid sync range")
        items: list[SyncEntry] = []
        position = after + 1
        while position <= ceiling and len(items) < limit:
            bucket = (position - 1) // BUCKET_SIZE
            end = min(ceiling, (bucket + 1) * BUCKET_SIZE)
            page = await self.session.execute(
                quorum(
                    "SELECT payload FROM user_sync WHERE user_id=%s AND bucket=%s AND sequence >= %s AND sequence <= %s LIMIT %s"
                ),
                (user_id, bucket, position, end, limit - len(items)),
            )
            items.extend(
                SyncEntry.model_validate_json(
                    PayloadRow.model_validate(row, from_attributes=True).payload
                )
                for row in page.current_rows
            )
            position = end + 1
        scanned = items[-1].sequence if items else after
        groups = (
            await self._group_snapshots(
                [
                    item.dialog_id
                    for item in items
                    if item.group_scoped or item.type.startswith("group.")
                ]
            )
            if include_groups
            else {}
        )
        visible = []
        for item in items:
            if item.group_scoped or item.type.startswith("group."):
                if not include_groups:
                    continue
                snapshot = groups[item.dialog_id]
                is_member = snapshot is not None and user_id in snapshot.dialog
                if item.type in GroupDepartureEvent and is_member:
                    continue
                if item.type not in GroupDepartureEvent and not is_member:
                    continue
            visible.append(item)
        return SyncBatch(
            items=await self._refresh_sync_messages(user_id, visible),
            through=ceiling,
            scanned_through=scanned,
        )

    async def _refresh_sync_messages(
        self, user_id: UUID, items: list[SyncEntry]
    ) -> tuple[SyncEntry, ...]:
        keys = dict.fromkeys(
            (item.dialog_id, item.message.id)
            for item in items
            if isinstance(item.message, MessageDTO)
        )
        replacements: dict[tuple[UUID, UUID], MessageSnapshotDTO] = {}
        for batch in batched(keys, GROUP_READ_CONCURRENCY, strict=False):
            current = await asyncio.gather(
                *(
                    self._read_current_message(dialog_id, message_id)
                    for dialog_id, message_id in batch
                )
            )
            for key, (message, pending) in zip(batch, current, strict=True):
                if message is None:
                    raise StorageUnavailableError("Sync message is missing")
                if pending or message.is_deleted:
                    replacements[key] = message_snapshot(message)
        groups = await self._group_snapshots(
            [item.dialog_id for item in items if item.group_scoped and item.message]
        )
        visible = []
        for item in items:
            if item.group_scoped and item.message:
                snapshot = groups[item.dialog_id]
                if snapshot is None or user_id not in snapshot.dialog:
                    continue
            if item.message:
                replacement = replacements.get((item.dialog_id, item.message.id))
                if (
                    replacement is not None
                    and replacement.version >= item.message.version
                ):
                    item = item.model_copy(update={"message": replacement})
            visible.append(item)
        return tuple(visible)

    @storage_boundary
    async def dialogs(
        self,
        user_id: UUID,
        *,
        after: int,
        through: int | None,
        limit: int,
        include_groups: bool = False,
    ) -> DialogBatch:
        published, last_card = await self.journal.bounds(user_id)
        # An issued cursor may have captured the older, wider sync boundary.
        ceiling = last_card if through is None else min(through, published)
        if not 1 <= limit <= MAX_PAGE_SIZE or not 0 <= after <= ceiling:
            raise ValueError("Invalid dialog range")
        if after >= last_card:
            return DialogBatch(items=(), through=ceiling, upper=ceiling)
        items: list[DialogSummary] = []
        position = after + 1
        # Legacy gaps without a link are scanned incrementally.
        last_scanned = after
        for _ in range(4):
            if position > ceiling or len(items) >= limit:
                break
            bucket = (position - 1) // BUCKET_SIZE
            end = min(ceiling, (bucket + 1) * BUCKET_SIZE)
            page = await self.session.execute(
                serial_read(
                    "SELECT ordinal, payload FROM user_dialogs WHERE user_id=%s AND bucket=%s AND ordinal >= %s AND ordinal <= %s LIMIT %s"
                ),
                (user_id, bucket, position, end, limit - len(items)),
            )

            class CardRow(PayloadRow):
                ordinal: int

            rows = [
                CardRow.model_validate(row, from_attributes=True)
                for row in page.current_rows
            ]
            items.extend(DialogSummary.model_validate_json(row.payload) for row in rows)
            last_scanned = rows[-1].ordinal if len(items) >= limit else end
            position = end + 1
            if not rows and position <= ceiling:
                next_bucket = await self.journal.next_bucket(user_id, bucket)
                position = min(ceiling + 1, next_bucket * BUCKET_SIZE + 1)
                last_scanned = position - 1
            if last_scanned >= last_card:
                last_scanned = ceiling
                break
        groups = (
            await self._group_snapshots(
                [card.id for card in items if card.kind == "GROUP"]
            )
            if include_groups
            else {}
        )
        visible = []
        for card in items:
            result = await self._visible_card(user_id, card, groups.get(card.id))
            if result is not None:
                visible.append(result)
        return DialogBatch(items=tuple(visible), through=last_scanned, upper=ceiling)
