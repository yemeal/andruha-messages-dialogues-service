from uuid import UUID

from app.application.commands.groups.limits import MAX_GROUP_COMMAND_ATTEMPTS
from app.application.dto.messages import message_snapshot
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import GroupReadConflictError
from app.application.ports.queries.messages import MessageReadsProtocol
from app.application.ports.queries.receipts import ReceiptReadsProtocol
from app.application.queries.dialogues.get_dialog_kind.handler import (
    GetDialogKindHandler,
)
from app.application.queries.dialogues.get_dialog_kind.query import GetDialogKindQuery
from app.application.queries.dialogues.get_message_history.query import (
    GetMessageHistoryQuery,
)
from app.application.queries.dialogues.get_message_history.result import (
    GetMessageHistoryResult,
)
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.aggregates.message import Message
from app.domain.aggregates.receipt_watermark import ReceiptWatermark
from app.domain.aggregates.saved_dialog import SavedDialog
from app.domain.policies.message_delivery import (
    MessageDeliveryPolicy,
    MessageDeliveryStatus,
)


def _delivery_statuses(
    items: tuple[Message, ...],
    actor_id: UUID,
    dialog: DirectDialog | GroupDialog | SavedDialog,
    receipts: tuple[ReceiptWatermark, ...],
) -> tuple[MessageDeliveryStatus | None, ...]:
    own = next((item for item in receipts if item.user_id == actor_id), None)
    others = tuple(item for item in receipts if item.user_id != actor_id)
    furthest_read = max(
        others,
        key=lambda item: item.read_through.position.value if item.read_through else 0,
        default=None,
    )
    furthest_delivery = max(
        others,
        key=lambda item: (
            item.delivered_through.position.value if item.delivered_through else 0
        ),
        default=None,
    )
    statuses = []
    for message in items:
        if message.is_deleted:
            statuses.append(None)
        elif isinstance(dialog, SavedDialog):
            statuses.append(MessageDeliveryStatus.SENT)
        elif not message.is_sent_by(actor_id):
            statuses.append(
                MessageDeliveryPolicy.status_for(
                    message, own, dialog=dialog, recipient_id=actor_id
                )
            )
        else:
            status = MessageDeliveryStatus.SENT
            for watermark in (furthest_read, furthest_delivery):
                if watermark is not None:
                    status = MessageDeliveryPolicy.status_for(
                        message,
                        watermark,
                        dialog=dialog,
                        recipient_id=watermark.user_id,
                    )
                    if status is MessageDeliveryStatus.READ:
                        break
            statuses.append(status)
    return tuple(statuses)


class GetMessageHistoryHandler:
    def __init__(
        self,
        get_dialog_kind: GetDialogKindHandler,
        messages: MessageReadsProtocol,
        receipts: ReceiptReadsProtocol,
    ) -> None:
        self._get_dialog_kind = get_dialog_kind
        self._messages = messages
        self._receipts = receipts

    async def __call__(self, query: GetMessageHistoryQuery) -> GetMessageHistoryResult:
        access = GetDialogKindQuery(actor_id=query.actor_id, dialog_id=query.dialog_id)
        for _ in range(MAX_GROUP_COMMAND_ATTEMPTS):
            _, revision, dialog = await self._get_dialog_kind.resolve_dialog(access)
            try:
                items, upper = await self._messages.history(
                    query.dialog_id,
                    after=query.after,
                    through=query.through,
                    limit=query.limit,
                    at_revision=revision,
                )
                statuses: tuple[MessageDeliveryStatus | None, ...] = ()
                if query.include_receipts and items:
                    members = (
                        tuple(sorted(dialog.members))
                        if isinstance(dialog, GroupDialog)
                        else dialog.as_tuple
                        if isinstance(dialog, DirectDialog)
                        else ()
                    )
                    receipts = await self._receipts.for_members(
                        query.dialog_id, members, at_revision=revision
                    )
                    statuses = _delivery_statuses(
                        items, query.actor_id, dialog, receipts
                    )
            except GroupReadConflictError:
                continue
            return GetMessageHistoryResult(
                items=tuple(message_snapshot(item) for item in items),
                through=upper,
                delivery_statuses=statuses,
            )
        raise StorageUnavailableError("Dialog history revision kept changing")
