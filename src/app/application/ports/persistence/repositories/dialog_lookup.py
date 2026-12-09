from enum import StrEnum
from typing import Protocol
from uuid import UUID


class DialogKind(StrEnum):
    DIRECT = "DIRECT"
    GROUP = "GROUP"
    SAVED = "SAVED"


class DialogLookupProtocol(Protocol):
    """Определяет тип диалога по ID для выбора обработчика команды."""

    async def get_dialog_kind(self, dialog_id: UUID) -> DialogKind | None: ...
