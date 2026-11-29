from pydantic import Field

from app.application.dto.base import BaseDTO
from app.application.dto.messages import MessageSnapshotDTO
from app.domain.policies.message_delivery import MessageDeliveryStatus


class GetMessageHistoryResult(BaseDTO):
    items: tuple[MessageSnapshotDTO, ...]
    through: int
    delivery_statuses: tuple[MessageDeliveryStatus | None, ...] = Field(default=())
