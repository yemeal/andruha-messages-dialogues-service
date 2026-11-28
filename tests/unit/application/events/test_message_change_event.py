from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.application.events.factory import EventFactory
from app.domain.aggregates.message import Message
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.message_content import MessageContent
from app.domain.value_objects.message_position import MessagePosition


def test_edit_outbox_event_identifies_version_without_private_body():
    actor = UUID("019c4000-0000-7000-8000-000000000004")
    message_id = UUID("019c4000-0000-7000-8000-000000000005")
    dialog_id = UUID("019c4000-0000-7000-8000-000000000006")
    command_id = UUID("019c4000-0000-7000-8000-000000000007")
    client_id = UUID("019c4000-0000-7000-8000-000000000008")
    created_at = datetime(2026, 11, 28, tzinfo=UTC)
    message = Message.create(
        dialog_id=dialog_id,
        sender_id=actor,
        client_message_id=ClientMessageId(value=client_id),
        content=MessageContent.from_parts(text="draft", attachments=()),
        position=MessagePosition(dialog_id=dialog_id, value=5),
        message_id=message_id,
        now=created_at,
    )
    message.edit_text(
        actor_id=actor, text="private revision", now=created_at + timedelta(seconds=1)
    )
    event = EventFactory().create_message_change(
        message=message, target_user_id=actor, correlation_id=command_id
    )
    assert event.type == "message.edited.v1"
    assert event.key == str(actor)
    assert event.payload["correlationId"] == str(command_id)
    assert event.payload["payload"] == {
        "targetUserId": str(actor),
        "dialogId": str(dialog_id),
        "messageId": str(message_id),
        "position": 5,
        "version": 2,
        "isDeleted": False,
    }
