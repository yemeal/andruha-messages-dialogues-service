from app.application.dto.base import BaseDTO
from app.application.dto.messages import MessageSnapshotDTO


class SendGroupMessageResult(BaseDTO):
    message: MessageSnapshotDTO
    group_version: int
