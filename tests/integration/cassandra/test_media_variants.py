import json
from uuid import uuid7

import httpx2
import pytest

from app.infrastructure.object_storage import HTTPObjectStorage


@pytest.mark.integration
@pytest.mark.asyncio
async def test_member_gets_only_the_requested_variant_until_removed(
    cassandra_session,
) -> None:
    from test_http_message_media import (
        CHECKSUM,
        TICKET_EXPIRY,
        messenger,
        new_group,
        request_key,
    )

    owner, member = uuid7(), uuid7()
    actor = owner
    object_id = str(uuid7())
    issued = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/validate-use"):
            return httpx2.Response(
                200,
                json=[
                    {
                        "objectId": object_id,
                        "mediaType": "image/jpeg",
                        "sizeBytes": 3,
                        "sha256Base64": CHECKSUM,
                    }
                ],
            )
        assert request.url.path == f"/internal/v1/objects/{object_id}/download-ticket"
        body = json.loads(request.content)
        assert body["purpose"] == "message_attachment"
        variant = body.get("variant", "original")
        issued.append(variant)
        return httpx2.Response(
            200,
            json={"url": f"http://storage/{variant}", "expiresAt": TICKET_EXPIRY},
        )

    async with httpx2.AsyncClient(
        base_url="http://storage", transport=httpx2.MockTransport(respond)
    ) as media_http:
        storage = HTTPObjectStorage(media_http)
        async with messenger(cassandra_session, storage, lambda: actor) as client:
            group = await new_group(client, member)
            sent = await client.post(
                group + "/messages",
                json={"clientMessageId": str(uuid7()), "attachmentIds": [object_id]},
            )
            message = sent.json()["message"]["messageId"]
            path = f"{group}/messages/{message}/attachments/{object_id}/download"
            actor = member
            variants = ["thumbnail", "preview", "original"]
            for variant in variants:
                ticket = await client.get(path, params={"variant": variant})
                assert ticket.status_code == 200
                assert ticket.json()["url"] == f"http://storage/{variant}"
                assert "no-store" in ticket.headers["cache-control"]
            assert (await client.get(path + "?variant=key")).status_code == 422
            actor = owner
            removed = await client.delete(
                group + "/members/" + str(member), headers=request_key()
            )
            assert removed.status_code == 204
            actor = member
            for variant in variants:
                denied = await client.get(path, params={"variant": variant})
                assert denied.status_code == 404
            assert issued == variants
