from typing import Protocol
from uuid import UUID

from app.application.ports.persistence.models import CanonicalDialog
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.value_objects.direct_participants import DirectParticipants


class DirectDialogRepositoryProtocol(Protocol):
    async def get_by_id(self, dialog_id: UUID) -> DirectDialog | None: ...

    async def get_by_participants(
        self, participants: DirectParticipants
    ) -> DirectDialog | None: ...

    async def create_or_get(
        self, candidate: DirectDialog
    ) -> CanonicalDialog[DirectDialog]:
        """
        Атомарно создаёт или возвращает один диалог для пары в любом порядке.

        Возвращает ID и время создания сохранённой записи. Если результат записи
        неизвестен и его нельзя подтвердить, выдаёт `StorageUnavailableError`.
        """
        ...
