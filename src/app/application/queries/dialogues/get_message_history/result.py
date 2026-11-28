from app.application.dto.base import BaseDTO
from app.application.dto.messages import MessageSnapshotDTO


class GetMessageHistoryResult(BaseDTO):
    items: tuple[MessageSnapshotDTO, ...]
    through: int
