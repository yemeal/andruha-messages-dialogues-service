from uuid import UUID

import pytest

from app.domain.exceptions.messages import InvalidMessageAttachmentsError
from app.domain.value_objects.message_content import AttachmentSnapshot, MessageContent

MIB = 1024**2
CHECKSUM = "ungWv48Bz+pBQUDeXa4iI7ADYaOWF3qctBD/YfIAFa0="


def snapshots(*sizes: int) -> tuple[AttachmentSnapshot, ...]:
    return tuple(
        AttachmentSnapshot(
            object_id=UUID(int=index),
            media_type="application/pdf",
            size_bytes=size,
            sha256_base64=CHECKSUM,
        )
        for index, size in enumerate(sizes, start=1)
    )


def test_message_accepts_the_exact_combined_limit() -> None:
    metadata = snapshots(25 * MIB, 25 * MIB)
    ids = tuple(item.object_id for item in metadata)

    content = MessageContent.from_parts(attachments=ids, attachment_snapshots=metadata)

    assert content.attachment_snapshots == metadata
    assert content.text_value is None


def test_message_rejects_an_extra_byte_beyond_the_combined_limit() -> None:
    metadata = snapshots(25 * MIB, 25 * MIB, 1)

    with pytest.raises(InvalidMessageAttachmentsError):
        MessageContent.from_parts(
            attachments=tuple(item.object_id for item in metadata),
            attachment_snapshots=metadata,
        )


@pytest.mark.parametrize("order", [(1,), (2, 1), (1, 1), (1, 3)])
def test_snapshot_must_match_every_reference_in_order(order: tuple[int, ...]) -> None:
    metadata = snapshots(3, 5, 7)

    with pytest.raises(InvalidMessageAttachmentsError):
        MessageContent.from_parts(
            attachments=(metadata[0].object_id, metadata[1].object_id),
            attachment_snapshots=tuple(metadata[index - 1] for index in order),
        )
