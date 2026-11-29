from uuid import UUID

from app.application.dto.base import BaseDTO
from app.application.dto.receipts import MessageReaderDTO


class GetMessageReadersResult(BaseDTO):
    items: tuple[MessageReaderDTO, ...]
    next_after: UUID | None
