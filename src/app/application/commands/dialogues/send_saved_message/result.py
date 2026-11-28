from app.application.dto.base import BaseDTO
from app.application.dto.messages import MessageSnapshotDTO


class SendSavedMessageResult(BaseDTO):
    message: MessageSnapshotDTO
