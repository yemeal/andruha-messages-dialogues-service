from datetime import UTC, datetime
from uuid import uuid7

from app.application.dto.attachments import AttachmentSnapshotDTO
from app.application.dto.messages import MessageDTO
from app.application.events.factory import EventFactory
from app.domain.aggregates.message import Message
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.message_content import MessageContent
from app.domain.value_objects.message_position import MessagePosition


def test_attachment_name_survives_history_reload_without_changing_v1_event() -> None:
    dialog_id, object_id = uuid7(), uuid7()
    metadata = {
        "objectId": str(object_id),
        "mediaType": "image/png",
        "sizeBytes": 86,
        "sha256Base64": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
    }
    attachment = metadata | {"fileName": "Лето 2026.PNG", "asFile": True}
    message = Message.create(
        dialog_id=dialog_id,
        sender_id=uuid7(),
        client_message_id=ClientMessageId.generate(),
        content=MessageContent.from_parts(
            attachments=(object_id,),
            attachment_snapshots=(AttachmentSnapshotDTO.model_validate(attachment),),
        ),
        position=MessagePosition(dialog_id=dialog_id, value=1),
        now=datetime(2026, 12, 12, tzinfo=UTC),
    )
    saved = Message.model_validate_json(message.model_dump_json())
    item = MessageDTO.from_domain(saved).attachments[0]
    assert item.model_dump(mode="json", by_alias=True) == attachment
    event = EventFactory().create_message_persisted(
        message=saved, correlation_id=uuid7()
    )
    assert event.payload["payload"]["message"]["attachments"] == [metadata]
