from app.application.dto.base import BaseDTO
from app.application.dto.messages import MessageDTO


class GetMessageHistoryResult(BaseDTO):
    items: tuple[MessageDTO, ...]
    through: int
