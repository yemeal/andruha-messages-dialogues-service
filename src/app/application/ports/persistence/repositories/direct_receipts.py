from typing import Protocol
from uuid import UUID

from app.domain.aggregates.receipt_watermark import ReceiptWatermark


class DirectReceiptRepositoryProtocol(Protocol):
    """
    Хранилище границ доставки и прочтения в личном диалоге.

    Версия границы растёт при каждом изменении и проверяется при записи.
    """

    async def get_watermark(
        self, dialog_id: UUID, user_id: UUID
    ) -> ReceiptWatermark | None:
        """Читает границы доставки и прочтения участника личного диалога."""
        ...

    async def save_watermark(
        self, watermark: ReceiptWatermark, *, expected_version: int
    ) -> bool:
        """
        Атомарно сохраняет границы при совпадении `expected_version`.

        Возвращает `True` при успехе и `False` при конфликте версий.
        """
        ...
