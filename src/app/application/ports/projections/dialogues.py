from enum import StrEnum
from typing import Protocol
from uuid import UUID

from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.aggregates.saved_dialog import SavedDialog


class GroupDepartureEvent(StrEnum):
    REMOVED = "group.member_removed"
    LEFT = "group.member_left"


class GroupRemovalNotifications(Protocol):
    async def ensure_removal_notice(
        self,
        user_id: UUID,
        dialog_id: UUID,
        command_id: UUID,
        event: GroupDepartureEvent,
    ) -> None:
        """Confirm the removed user's control event for this accepted command."""
        ...


class DialogProjectionsProtocol(Protocol):
    async def ensure_for_user(
        self, user_id: UUID, dialog: DirectDialog | SavedDialog | GroupDialog
    ) -> None:
        """Подтверждает карточку и список канонического диалога для user_id.

        Повтор безопасен после частичной записи и использует ID/created_at
        победителя. Начальные activity/preview/unread не заменяют более новые
        значения. Ожидаемый отказ выражается ProjectionUnavailableError.
        """
        ...
