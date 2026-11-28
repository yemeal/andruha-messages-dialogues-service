from app.application.dto.base import BaseDTO
from app.application.dto.messages import MessageSnapshotDTO


class SendDirectMessageResult(BaseDTO):
    message: MessageSnapshotDTO
