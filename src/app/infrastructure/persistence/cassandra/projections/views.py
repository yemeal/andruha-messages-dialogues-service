"""Position-bucketed history and a repairable, sequenced journal per user."""

import asyncio
from itertools import batched
from uuid import UUID

from cassandra.cluster import Session

from app.application.dto.groups import GroupDialogDTO
from app.application.dto.messages import MessageDTO
from app.application.dto.reading import DialogBatch, DialogSummary, SyncBatch, SyncEntry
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
    async def get_message(self, dialog_id: UUID, message_id: UUID) -> Message | None:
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
            return card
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
                    last_message = MessageDTO.from_domain(latest[0])
            group = GroupDialogDTO.from_domain(snapshot.dialog)
            return DialogSummary(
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
        return None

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
        return SyncBatch(items=tuple(visible), through=ceiling, scanned_through=scanned)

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
