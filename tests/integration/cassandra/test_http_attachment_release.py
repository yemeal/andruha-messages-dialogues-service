import json
from unittest.mock import AsyncMock
from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.object_storage import HTTPObjectStorage
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.integration
@pytest.mark.asyncio
async def test_saved_photo_release_survives_storage_outage_and_restart(
    cassandra_session,
):
    owner, client_id, photo = uuid7(), str(uuid7()), str(uuid7())
    binds = []
    releases = []
    available = False

    def storage(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/internal/v1/objects/validate-use":
            binds.append(request.headers.get("X-Client-Message-Id"))
            return httpx2.Response(
                200,
                json=[
                    {
                        "objectId": photo,
                        "mediaType": "image/png",
                        "sizeBytes": 3,
                        "sha256Base64": "ungWv48Bz+pBQUDeXa4iI7ADYaOWF3qctBD/YfIAFa0=",
                    }
                ],
            )
        assert request.url.path == "/internal/v1/objects/release-use"
        releases.append(json.loads(request.content))
        return httpx2.Response(200 if available else 503, json={})

    async with httpx2.AsyncClient(
        base_url="http://storage", transport=httpx2.MockTransport(storage)
    ) as media:

        def runtime():
            return MessagingRuntime(
                cassandra_session,
                AsyncMock(),
                None,
                CursorCodec(b"t" * 32),
                object_storage=HTTPObjectStorage(media),
            )

        initial = runtime()
        app = create_app(runtime=initial)
        app.dependency_overrides[get_actor] = lambda: owner
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        ) as client:
            card = (await client.post("/api/v1/dialogues/saved")).json()["dialog"]
            messages = f"/api/v1/dialogues/{card['dialogId']}/messages"
            sent = await client.post(
                messages, json={"clientMessageId": client_id, "attachmentIds": [photo]}
            )
            assert sent.status_code == 200
            assert binds == [client_id]
            assert not releases
            path = messages + "/" + sent.json()["message"]["messageId"]
            key = {"Idempotency-Key": str(uuid7())}
            removed = await client.delete(path, headers=key)
            assert removed.status_code == 200 and removed.json()["isDeleted"]
            assert (await client.delete(path, headers=key)).json() == removed.json()
        await initial.messages.repair_pending()
        expected = {
            "ownerId": str(owner),
            "clientMessageId": client_id,
            "objectIds": [photo],
        }
        assert releases and all(item == expected for item in releases)
        releases.clear()
        available = True
        restarted = runtime()
        await restarted.messages.repair_pending()
        await restarted.messages.repair_pending()
        assert releases == [expected]
