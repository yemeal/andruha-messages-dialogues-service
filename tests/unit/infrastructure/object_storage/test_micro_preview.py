from uuid import uuid7

import httpx2
import pytest

from app.application.dto.attachments import AttachmentSnapshotDTO
from app.domain.value_objects.message_content import MessageContent
from app.domain.value_objects.object_id import ObjectId
from app.infrastructure.object_storage import HTTPObjectStorage


@pytest.mark.asyncio
async def test_inline_micro_preview_survives_attachment_validation_and_snapshot() -> (
    None
):
    preview = (
        "UklGRkwAAABXRUJQVlA4IEAAAABwAwCdASowACAAPm02l0ikIyIhJWgAgA2JZwB2"
        "APwAAFfvhuAA/u8VB//93m/bzft5v+Gj//56ZrzB/TQAAAAA"
    )
    object_id = uuid7()
    metadata = {
        "objectId": str(object_id),
        "mediaType": "image/jpeg",
        "sizeBytes": 3,
        "sha256Base64": "ungWv48Bz+pBQUDeXa4iI7ADYaOWF3qctBD/YfIAFa0=",
        "microPreview": preview,
    }
    calls = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        return httpx2.Response(200, json=[metadata])

    async with httpx2.AsyncClient(
        base_url="http://storage", transport=httpx2.MockTransport(respond)
    ) as client:
        storage = HTTPObjectStorage(client)
        snapshots = await storage.require_ready(uuid7(), (ObjectId(value=object_id),))

    content = MessageContent.from_parts(
        attachments=(object_id,), attachment_snapshots=snapshots
    )
    restored = MessageContent.model_validate_json(content.model_dump_json())
    descriptor = AttachmentSnapshotDTO.model_validate(
        restored.attachment_snapshots[0], from_attributes=True
    )
    assert descriptor.model_dump(mode="json", by_alias=True) == metadata
    assert calls == ["/internal/v1/objects/validate-use"]
