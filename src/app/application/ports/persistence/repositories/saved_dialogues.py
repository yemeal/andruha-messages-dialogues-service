from typing import Protocol
from uuid import UUID

from app.application.ports.persistence.models import CanonicalDialog
from app.domain.aggregates.saved_dialog import SavedDialog


class SavedDialogRepositoryProtocol(Protocol):
    async def get_by_id(self, dialog_id: UUID) -> SavedDialog | None: ...

    async def get_by_owner(self, user_id: UUID) -> SavedDialog | None: ...

    async def create_or_get(
        self, candidate: SavedDialog
    ) -> CanonicalDialog[SavedDialog]:
        """
        Атомарно создаёт или возвращает единственный сохранённый диалог владельца.

        При конкуренции возвращает сохранённую запись. Неизвестный исход проверяет по
        ней или сообщает `StorageUnavailableError`.
        """
        ...
