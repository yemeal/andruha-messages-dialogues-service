"""Порядок вложений в подборках диалога."""

from collections.abc import Iterator
from enum import StrEnum
from typing import NamedTuple
from uuid import UUID

from app.domain.aggregates.message import Message
from app.domain.value_objects.message_content import AttachmentSnapshot
from app.domain.value_objects.message_link import message_links


class SharedKind(StrEnum):
    FILE = "file"
    MEDIA = "media"
    LINK = "link"


class SharedPart(NamedTuple):
    kind: SharedKind
    ordinal: int
    object_id: UUID | None
    attachment: AttachmentSnapshot | None
    url: str | None = None


def shared_parts(message: Message) -> Iterator[SharedPart]:
    """Оригиналы и старые вложения без описания доступны как файлы."""
    if message.content is None:
        return
    for ordinal, url in enumerate(message_links(message.text_value or "")):
        yield SharedPart(SharedKind.LINK, ordinal, None, None, url)
    snapshots = message.content.attachment_snapshots
    for ordinal, ref in enumerate(message.attachments):
        item = snapshots[ordinal] if snapshots else None
        media = (
            item is not None
            and not item.as_file
            and item.media_type.startswith(("image/", "video/"))
        )
        yield SharedPart(
            SharedKind.MEDIA if media else SharedKind.FILE, ordinal, ref.value, item
        )
