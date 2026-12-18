from datetime import UTC, datetime, timedelta
from uuid import uuid7

from app.domain.aggregates.message import Message
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.message_content import MessageContent
from app.domain.value_objects.message_position import MessagePosition


def test_attachment_snapshot_survives_reload_and_edit_and_is_cleared_on_delete() -> (
    None
):
    dialog_id, sender_id, object_id = uuid7(), uuid7(), uuid7()
    now = datetime(2026, 12, 11, tzinfo=UTC)
    snapshot = {
        "object_id": str(object_id),
        "media_type": "application/pdf",
        "size_bytes": 24,
        "sha256_base64": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
    }
    message = Message.create(
        dialog_id=dialog_id,
        sender_id=sender_id,
        client_message_id=ClientMessageId.from_uuid(uuid7()),
        content=MessageContent.model_validate(
            {
                "text": "first caption",
                "attachments": [object_id],
                "attachment_snapshots": [snapshot],
            }
        ),
        position=MessagePosition(dialog_id=dialog_id, value=1),
        now=now,
    )
    replay_intent = MessageContent.from_parts(
        text="first caption", attachments=(object_id,)
    )
    restored = Message.model_validate_json(message.model_dump_json())
    assert restored.matches_send(dialog_id, restored.send_key, replay_intent)

    restored.edit_text(actor_id=sender_id, text=None, now=now + timedelta(seconds=1))
    payload = restored.model_dump(mode="json")
    assert payload["content"]["attachment_snapshots"] == [snapshot]

    restored.delete(
        actor_id=sender_id, group_owner_id=None, now=now + timedelta(seconds=2)
    )
    assert restored.content is None
    assert restored.matches_send(dialog_id, restored.send_key, replay_intent)
