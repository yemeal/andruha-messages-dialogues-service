from uuid import uuid7

import httpx2
import pytest
from test_http_message_media import CHECKSUM, DIALOGUES, messenger, new_group

from app.infrastructure.object_storage import HTTPObjectStorage


@pytest.mark.integration
@pytest.mark.asyncio
async def test_micro_preview_is_inline_in_list_history_sync_and_shared_without_storage_reads(
    cassandra_session,
) -> None:
    owner, recipient = uuid7(), uuid7()
    actor = owner
    object_id = str(uuid7())
    preview = (
        "UklGRkwAAABXRUJQVlA4IEAAAABwAwCdASowACAAPm02l0ikIyIhJWgAgA2JZwB2"
        "APwAAFfvhuAA/u8VB//93m/bzft5v+Gj//56ZrzB/TQAAAAA"
    )
    descriptor = {
        "objectId": object_id,
        "mediaType": "image/jpeg",
        "sizeBytes": 3,
        "sha256Base64": CHECKSUM,
        "microPreview": preview,
    }
    calls = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        assert request.url.path == "/internal/v1/objects/validate-use"
        return httpx2.Response(200, json=[descriptor])

    async with httpx2.AsyncClient(
        base_url="http://storage", transport=httpx2.MockTransport(respond)
    ) as media_http:
        storage = HTTPObjectStorage(media_http)
        async with messenger(cassandra_session, storage, lambda: actor) as client:
            path = await new_group(client, recipient)
            sent = await client.post(
                path + "/messages",
                json={"clientMessageId": str(uuid7()), "attachmentIds": [object_id]},
            )
            assert sent.status_code == 200
            snapshot = sent.json()["message"]
            assert snapshot["attachments"] == [descriptor]

        # Новой инстанции приложения достаточно Cassandra, Storage больше не нужен.
        async with messenger(cassandra_session, storage, lambda: actor) as client:
            actor = recipient
            card = await client.get(DIALOGUES + "/?view=groups-v1")
            assert card.status_code == 200
            [dialog] = card.json()["items"]
            assert dialog["lastMessage"]["attachments"] == [descriptor]
            history = await client.get(path + "/messages")
            assert history.status_code == 200
            assert history.json()["items"][0]["attachments"] == [descriptor]
            shared = await client.get(path + "/shared?type=media")
            assert shared.status_code == 200
            assert shared.json()["items"][0]["attachment"] == descriptor
            sync = await client.get(DIALOGUES + "/sync?view=groups-v1")
            assert sync.status_code == 200
            assert any(
                item["message"] and item["message"].get("attachments") == [descriptor]
                for item in sync.json()["items"]
            )
    assert calls == ["/internal/v1/objects/validate-use"]
