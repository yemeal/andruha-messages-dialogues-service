"""Публикация карточек диалогов и упорядоченных событий синхронизации."""

from typing import Literal
from uuid import UUID, uuid5

from pydantic import BaseModel, Field

from app.application.dto.dialogues import DialogSummary
from app.application.dto.messages import MessageTombstoneDTO, message_snapshot
from app.application.dto.receipts import ReceiptWatermarkDTO
from app.application.dto.sync import SendRejectionDTO, SyncEntry
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.ports.projections.dialogues import GroupDepartureEvent
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.aggregates.message import Message
from app.domain.aggregates.saved_dialog import SavedDialog
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.driver.records import (
    PayloadRow,
    SequenceRow,
    VersionedRow,
)
from app.infrastructure.persistence.cassandra.driver.statements import (
    conditional_write,
    quorum,
    serial_read,
)
from app.infrastructure.persistence.cassandra.limits import (
    BUCKET_SIZE,
    MAX_ATTEMPTS,
    MAX_USER_PENDING_BYTES,
    WORK_CAPACITY,
)

type Dialog = DirectDialog | SavedDialog


class DialogChange(BaseModel):
    key: str
    sequence: int
    dialog: DirectDialog | SavedDialog | DialogSummary
    event_id: UUID
    event_type: str
    message: Message | None = Field(default=None)
    card_ordinal: int | None = None


class GroupChangeNotice(BaseModel):
    dialog_id: UUID
    command_id: UUID
    sequence: int
    event_type: Literal[
        "group.members_changed", "group.renamed", "group.ownership_transferred"
    ]

    @property
    def key(self) -> str:
        return f"{self.event_type}:{self.dialog_id}:{self.command_id}"

    def entry(self) -> SyncEntry:
        return SyncEntry(
            sequence=self.sequence,
            event_id=uuid5(self.dialog_id, self.key),
            type=self.event_type,
            dialog_id=self.dialog_id,
            group_scoped=True,
        )


class RemovalNotice(BaseModel):
    dialog_id: UUID
    command_id: UUID
    sequence: int
    event_type: GroupDepartureEvent = Field(default=GroupDepartureEvent.REMOVED)

    @property
    def key(self) -> str:
        return f"{self.event_type}:{self.dialog_id}:{self.command_id}"

    def entry(self) -> SyncEntry:
        return SyncEntry(
            sequence=self.sequence,
            event_id=uuid5(self.dialog_id, f"{self.event_type}:{self.command_id}"),
            type=self.event_type,
            dialog_id=self.dialog_id,
        )


class ReceiptNotice(BaseModel):
    event_id: UUID
    event_type: str
    sequence: int = Field(default=0)
    receipt: ReceiptWatermarkDTO
    group_scoped: bool = Field(default=False)

    @property
    def key(self) -> str:
        return f"{self.event_type}:{self.event_id}"

    def entry(self) -> SyncEntry:
        return SyncEntry(
            sequence=self.sequence,
            event_id=self.event_id,
            type=self.event_type,
            dialog_id=self.receipt.dialog_id,
            receipt=self.receipt,
            group_scoped=self.group_scoped,
        )


class SendRejectionNotice(BaseModel):
    event_id: UUID
    dialog_id: UUID
    rejection: SendRejectionDTO
    sequence: int = Field(default=0)

    @property
    def key(self) -> str:
        return f"message.rejected.v1:{self.event_id}"

    def entry(self) -> SyncEntry:
        return SyncEntry(
            sequence=self.sequence,
            event_id=self.event_id,
            type="message.rejected.v1",
            dialog_id=self.dialog_id,
            send_rejection=self.rejection,
        )


type UserProjectionChange = (
    DialogChange
    | RemovalNotice
    | GroupChangeNotice
    | ReceiptNotice
    | SendRejectionNotice
)


class _State(BaseModel):
    last_sequence: int = Field(default=0)
    published_sequence: int = Field(default=0)
    published_card: int | None = None
    pending: tuple[UserProjectionChange, ...] = Field(default=())


class _Bounds(BaseModel):
    revision: int
    bounds_revision: int | None
    published_sequence: int | None
    published_card: int | None


class _Ordinal(BaseModel):
    ordinal: int


class _BucketLink(BaseModel):
    next_bucket: int


class _Card(BaseModel):
    last_position: int


def _summary(dialog: Dialog, message: Message | None = None) -> DialogSummary:
    return DialogSummary(
        id=dialog.id,
        kind="DIRECT" if isinstance(dialog, DirectDialog) else "SAVED",
        participant_ids=dialog.as_tuple
        if isinstance(dialog, DirectDialog)
        else (dialog.user_id,),
        created_at=dialog.created_at,
        last_position=message.position.value if message else 0,
        last_message=message_snapshot(message) if message else None,
    )


class UserProjectionJournal:
    def __init__(self, session: AsyncCassandraSession) -> None:
        self.session = session

    async def bounds(self, user_id: UUID) -> tuple[int, int]:
        page = await self.session.execute(
            serial_read(
                "SELECT revision, bounds_revision, published_sequence, published_card "
                "FROM user_projection_state WHERE user_id=%s",
                partition=user_id,
            ),
            (user_id,),
        )
        if (row := page.one()) is None:
            return 0, 0
        bounds = _Bounds.model_validate(row, from_attributes=True)
        if (
            bounds.revision == bounds.bounds_revision
            and bounds.published_sequence is not None
        ):
            sequence, card = bounds.published_sequence, bounds.published_card
        else:
            # A pre-V005 writer advances only the JSON head.
            _, state = await self._state(user_id)
            sequence, card = state.published_sequence, state.published_card
        return sequence, sequence if card is None else card

    async def _link_gap(
        self, user_id: UUID, previous: int | None, ordinal: int
    ) -> None:
        if previous is None:
            return
        first_empty = (previous - 1) // BUCKET_SIZE + 1 if previous else 0
        target = (ordinal - 1) // BUCKET_SIZE
        if target > first_empty:
            # Published ordinals are immutable. Replaying this link writes the same target.
            await self.session.execute(
                quorum(
                    "INSERT INTO user_dialog_bucket_links (user_id, empty_bucket, next_bucket) VALUES (%s, %s, %s)"
                ),
                (user_id, first_empty, target),
            )

    async def next_bucket(self, user_id: UUID, empty_bucket: int) -> int:
        page = await self.session.execute(
            quorum(
                "SELECT next_bucket FROM user_dialog_bucket_links WHERE user_id=%s AND empty_bucket=%s"
            ),
            (user_id, empty_bucket),
        )
        if (row := page.one()) is None:
            return empty_bucket + 1
        return _BucketLink.model_validate(row, from_attributes=True).next_bucket

    async def index_existing_cards(self, user_id: UUID) -> bool:
        """
        Индексирует пропуски до опубликованной границы и сверяет ревизию перед записью.
        """
        revision, state = await self._state(user_id)
        if not revision:
            return True
        previous = 0
        for bucket in range(
            (state.published_sequence + BUCKET_SIZE - 1) // BUCKET_SIZE
        ):
            page = await self.session.execute(
                serial_read(
                    "SELECT ordinal FROM user_dialogs WHERE user_id=%s AND bucket=%s "
                    "AND ordinal <= %s ORDER BY ordinal DESC LIMIT 1"
                ),
                (user_id, bucket, state.published_sequence),
            )
            if (row := page.one()) is not None:
                ordinal = _Ordinal.model_validate(row, from_attributes=True).ordinal
                await self._link_gap(user_id, previous, ordinal)
                previous = ordinal
        return await self._cas(
            user_id, revision, state.model_copy(update={"published_card": previous})
        )

    async def dialog_ordinal(self, user_id: UUID, dialog_id: UUID) -> int | None:
        return await self._sequence(user_id, "dialog:" + str(dialog_id))

    async def _state(self, user_id: UUID) -> tuple[int, _State]:
        page = await self.session.execute(
            serial_read(
                "SELECT revision, payload FROM user_projection_state WHERE user_id=%s",
                partition=user_id,
            ),
            (user_id,),
        )
        row = page.one()
        if row is None:
            return 0, _State(published_card=0)
        record = VersionedRow.model_validate(row, from_attributes=True)
        return record.revision, _State.model_validate_json(record.payload)

    async def _sequence(self, user_id: UUID, key: str) -> int | None:
        page = await self.session.execute(
            quorum(
                "SELECT sequence FROM user_projection_results WHERE user_id=%s AND event_key=%s"
            ),
            (user_id, key),
        )
        row = page.one()
        return (
            SequenceRow.model_validate(row, from_attributes=True).sequence
            if row
            else None
        )

    async def _cas(self, user_id: UUID, revision: int, state: _State) -> bool:
        payload = state.model_dump_json()
        if len(payload.encode()) > MAX_USER_PENDING_BYTES:
            raise StorageUnavailableError("User projection backlog is full")
        if revision == 0:
            page = await self.session.execute(
                conditional_write(
                    "INSERT INTO user_projection_state (user_id, revision, payload, bounds_revision, published_sequence, published_card) VALUES (%s, 1, %s, 1, %s, %s) IF NOT EXISTS",
                    partition=user_id,
                ),
                (user_id, payload, state.published_sequence, state.published_card),
            )
        else:
            page = await self.session.execute(
                conditional_write(
                    "UPDATE user_projection_state SET revision=%s, payload=%s, bounds_revision=%s, published_sequence=%s, published_card=%s WHERE user_id=%s IF revision=%s",
                    partition=user_id,
                ),
                (
                    revision + 1,
                    payload,
                    revision + 1,
                    state.published_sequence,
                    state.published_card,
                    user_id,
                    revision,
                ),
            )
        return page.was_applied

    async def _effect(self, user_id: UUID, change: UserProjectionChange) -> None:
        if not isinstance(change, DialogChange):
            await self._publish_entry(user_id, change.key, change.entry())
            return
        if change.message is None:
            ordinal = change.sequence
            card = (
                change.dialog
                if isinstance(change.dialog, DialogSummary)
                else _summary(change.dialog)
            )
            await self.session.execute(
                conditional_write(
                    "INSERT INTO user_dialogs (user_id, bucket, ordinal, last_position, payload) VALUES (%s, %s, %s, 0, %s) IF NOT EXISTS"
                ),
                (
                    user_id,
                    (ordinal - 1) // BUCKET_SIZE,
                    ordinal,
                    card.model_dump_json(),
                ),
            )
        else:
            card = (
                change.dialog.model_copy(
                    update={
                        "last_position": change.message.position.value,
                        "last_message": message_snapshot(change.message),
                    }
                )
                if isinstance(change.dialog, DialogSummary)
                else _summary(change.dialog, change.message)
            )
            ordinal = change.card_ordinal or await self.dialog_ordinal(
                user_id, change.dialog.id
            )
            if ordinal is None:
                raise StorageUnavailableError("Dialog projection is incomplete")
            await self._advance_preview(user_id, ordinal, card)
        entry = SyncEntry(
            group_scoped=isinstance(change.dialog, DialogSummary)
            and change.dialog.kind == "GROUP",
            sequence=change.sequence,
            event_id=change.event_id,
            type=change.event_type,
            dialog_id=change.dialog.id,
            message=message_snapshot(change.message) if change.message else None,
        )
        await self._publish_entry(user_id, change.key, entry)

    async def _advance_preview(
        self, user_id: UUID, ordinal: int, card: DialogSummary
    ) -> None:
        payload = card.model_dump_json()
        key = (user_id, (ordinal - 1) // BUCKET_SIZE, ordinal)
        position = card.last_position
        updated = await self.session.execute(
            conditional_write(
                "UPDATE user_dialogs SET last_position=%s, payload=%s WHERE user_id=%s AND bucket=%s AND ordinal=%s IF last_position < %s"
            ),
            (position, payload, *key, position),
        )
        if updated.was_applied:
            return
        stored = _Card.model_validate(updated.one(), from_attributes=True)
        if stored.last_position < position:
            raise StorageUnavailableError("Activity projection is incomplete")
        if stored.last_position > position or card.last_message is None:
            return
        for _ in range(MAX_ATTEMPTS):
            page = await self.session.execute(
                serial_read(
                    "SELECT payload FROM user_dialogs WHERE user_id=%s AND bucket=%s AND ordinal=%s"
                ),
                key,
            )
            row = page.one()
            if row is None:
                raise StorageUnavailableError("Activity projection is incomplete")
            previous = PayloadRow.model_validate(row, from_attributes=True).payload
            current = DialogSummary.model_validate_json(previous)
            if current.last_position > position:
                return
            if isinstance(current.last_message, MessageTombstoneDTO) or (
                current.last_message
                and current.last_message.version >= card.last_message.version
            ):
                return
            changed = await self.session.execute(
                conditional_write(
                    "UPDATE user_dialogs SET payload=%s WHERE user_id=%s AND bucket=%s AND ordinal=%s "
                    "IF last_position=%s AND payload=%s"
                ),
                (payload, *key, position, previous),
            )
            if changed.was_applied:
                return
        raise StorageUnavailableError("Activity projection is busy")

    async def _publish_entry(self, user_id: UUID, key: str, entry: SyncEntry) -> None:
        await self.session.execute(
            quorum(
                "INSERT INTO user_sync (user_id, bucket, sequence, payload) VALUES (%s, %s, %s, %s)"
            ),
            (
                user_id,
                (entry.sequence - 1) // BUCKET_SIZE,
                entry.sequence,
                entry.model_dump_json(),
            ),
        )
        await self.session.execute(
            quorum(
                "INSERT INTO user_projection_results (user_id, event_key, sequence) VALUES (%s, %s, %s)"
            ),
            (user_id, key, entry.sequence),
        )

    async def _drain(self, user_id: UUID, revision: int, state: _State) -> None:
        for _ in range(MAX_ATTEMPTS):
            if not state.pending:
                return
            last_card = state.published_card
            for change in state.pending:
                await self._effect(user_id, change)
                if isinstance(change, DialogChange) and change.message is None:
                    await self._link_gap(user_id, last_card, change.sequence)
                    last_card = change.sequence
            cleared = _State(
                last_sequence=state.last_sequence,
                published_sequence=state.last_sequence,
                published_card=last_card,
            )
            if await self._cas(user_id, revision, cleared):
                return
            revision, state = await self._state(user_id)
        raise StorageUnavailableError("User projection is busy")

    async def append(self, user_id: UUID, change: UserProjectionChange) -> None:
        for _ in range(MAX_ATTEMPTS):
            revision, state = await self._state(user_id)
            # Read the durable receipt AFTER the head. Retirement advances revision,
            # fencing a stale absence that could otherwise allocate a second sequence.
            existing = await self._sequence(user_id, change.key)
            if existing is not None and existing <= state.published_sequence:
                return
            if existing is not None or any(
                item.key == change.key for item in state.pending
            ):
                # The receipt may have become visible after our head read.
                revision, state = await self._state(user_id)
                await self._drain(user_id, revision, state)
                return
            if len(state.pending) >= WORK_CAPACITY:
                raise StorageUnavailableError("User projection backlog is full")
            sequence = state.last_sequence + 1
            next_change = change.model_copy(update={"sequence": sequence})
            next_state = _State(
                last_sequence=sequence,
                published_sequence=state.published_sequence,
                published_card=state.published_card,
                pending=(*state.pending, next_change),
            )
            if await self._cas(user_id, revision, next_state):
                await self._drain(user_id, revision + 1, next_state)
                return
        raise StorageUnavailableError("User projection acceptance is busy")
