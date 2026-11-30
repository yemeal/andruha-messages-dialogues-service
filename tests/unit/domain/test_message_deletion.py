from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from app.domain.aggregates.message import Message
from app.domain.exceptions.messages import MessageDeletedError
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.message_content import MessageContent
from app.domain.value_objects.message_position import MessagePosition
from app.domain.value_objects.object_id import ObjectId


def test_delete_keeps_send_identity_and_does_not_count_as_an_edit():
    author = UUID("019c4000-0000-7000-8000-000000000004")
    dialog_id = UUID("019c4000-0000-7000-8000-000000000006")
    client_id = UUID("019c4000-0000-7000-8000-000000000008")
    picture = ObjectId(value=UUID("019c4000-0000-7000-8000-000000000009"))
    created_at = datetime(2026, 11, 28, tzinfo=UTC)
    content = MessageContent.from_parts(text="caption", attachments=(picture,))
    position = MessagePosition(dialog_id=dialog_id, value=7)
    message = Message.create(
        dialog_id=dialog_id,
        sender_id=author,
        client_message_id=ClientMessageId(value=client_id),
        content=content,
        position=position,
        now=created_at,
    )
    identity = message.id, message.send_key
    deleted_at = created_at + timedelta(seconds=3)
    assert message.delete(actor_id=author, group_owner_id=None, now=deleted_at)
    assert message.is_deleted
    assert message.version == 2
    assert message.content is None
    assert message.attachments == ()
    assert not message.is_edited
    assert message.edited_at is None
    assert (message.id, message.send_key) == identity
    assert message.position == position
    assert message.matches_send(dialog_id, message.send_key, content)
    assert not message.matches_send(
        dialog_id, message.send_key, MessageContent.from_text("caption")
    )
    assert not message.delete(
        actor_id=author, group_owner_id=None, now=deleted_at + timedelta(seconds=1)
    )
    with pytest.raises(MessageDeletedError):
        message.edit_text(actor_id=author, text="new", now=deleted_at)
    assert message.version == 2
