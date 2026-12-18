from datetime import datetime
from uuid import UUID

from app.application.dto.attachments import AttachmentSnapshotDTO
from app.application.dto.base import BaseDTO
from app.domain.policies.shared_content import SharedKind


class SharedItem(BaseDTO):
    message_id: UUID
    sender_id: UUID
    sent_at: datetime
    position: int
    version: int
    kind: SharedKind
    ordinal: int
    object_id: UUID | None
    url: str | None
    attachment: AttachmentSnapshotDTO | None


class SharedPage(BaseDTO):
    items: tuple[SharedItem, ...]
    through: int
    resume_position: int
    resume_ordinal: int = 0
