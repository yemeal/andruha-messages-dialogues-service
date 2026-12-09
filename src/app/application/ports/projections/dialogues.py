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
        """Подтверждает событие выхода или исключения для выбывшего участника."""
        ...


class DialogProjectionsProtocol(Protocol):
    async def ensure_for_user(
        self, user_id: UUID, dialog: DirectDialog | SavedDialog | GroupDialog
    ) -> None:
        """
        Подтверждает карточку и запись диалога в списке пользователя.

        Повтор использует ID и время создания канонического диалога и сохраняет более
        свежие активность, предпросмотр и счётчик непрочитанных. При отказе выдаёт
        `ProjectionUnavailableError`.
        """
        ...
