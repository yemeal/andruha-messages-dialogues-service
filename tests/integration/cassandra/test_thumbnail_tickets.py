import json
from uuid import uuid7

import httpx2
import pytest

from app.infrastructure.object_storage import HTTPObjectStorage


@pytest.mark.integration
@pytest.mark.asyncio
async def test_gallery_distinguishes_pending_failed_and_inaccessible_items(
    cassandra_session,
) -> None:
    from test_http_message_media import CHECKSUM, TICKET_EXPIRY, messenger, new_group

    owner = uuid7()
    ready, pending, failed, unrelated = [str(uuid7()) for _ in range(4)]
    album = [ready, pending, failed]
    metadata = [
        {
            "objectId": item,
            "mediaType": "image/jpeg",
            "sizeBytes": 3,
            "sha256Base64": CHECKSUM,
        }
        for item in album
    ]

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/validate-use"):
            return httpx2.Response(200, json=metadata)
        assert json.loads(request.content) == {
            "purpose": "message_attachment",
            "variant": "thumbnail",
        }
        item = request.url.path.split("/")[-2]
        assert item in album
        if item == pending:
            return httpx2.Response(409, json={"code": "storage.variant_pending"})
        if item == failed:
            return httpx2.Response(422, json={"code": "storage.variant_unavailable"})
        return httpx2.Response(
            200,
            json={"url": "http://storage/thumbnail", "expiresAt": TICKET_EXPIRY},
        )

    async with httpx2.AsyncClient(
        base_url="http://storage", transport=httpx2.MockTransport(respond)
    ) as media_http:
        storage = HTTPObjectStorage(media_http)
        async with messenger(cassandra_session, storage, lambda: owner) as client:
            group = await new_group(client, uuid7())
            sent = await client.post(
                group + "/messages",
                json={"clientMessageId": str(uuid7()), "attachmentIds": album},
            )
            message = sent.json()["message"]["messageId"]
            items = [
                {"messageId": message, "objectId": item}
                for item in [ready, unrelated, pending, failed]
            ]
            batch = await client.post(group + "/attachments/thumbnails", json=items)
            assert batch.status_code == 200
            assert "no-store" in batch.headers["cache-control"]
            tickets = batch.json()
            assert tickets[0]["url"] == "http://storage/thumbnail"
            assert tickets[1:] == [
                {"code": "not_found"},
                {"code": "variant_pending"},
                {"code": "variant_unavailable"},
            ]
            for item, status, code in (
                (pending, 409, "variant_pending"),
                (failed, 422, "variant_unavailable"),
            ):
                url = f"{group}/messages/{message}/attachments/{item}/download"
                error = await client.get(url + "?variant=thumbnail")
                assert error.status_code == status
                assert error.json()["code"] == code
                if status == 409:
                    assert error.headers["retry-after"] == "1"
