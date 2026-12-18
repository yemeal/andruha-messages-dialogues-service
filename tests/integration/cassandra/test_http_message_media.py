import json
from collections.abc import Callable
from unittest.mock import AsyncMock
from uuid import UUID, uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.object_storage import HTTPObjectStorage
from app.infrastructure.security.cursors import CursorCodec

DIALOGUES = "/api/v1/dialogues"
OBJECTS = "/internal/v1/objects"
CHECKSUM = "ungWv48Bz+pBQUDeXa4iI7ADYaOWF3qctBD/YfIAFa0="
TICKET_EXPIRY = "2026-12-13T04:05:00Z"


def request_key() -> dict[str, str]:
    return {"Idempotency-Key": str(uuid7())}


def messenger(
    cassandra_session, storage: HTTPObjectStorage, actor: Callable[[], UUID]
) -> httpx2.AsyncClient:
    identity = AsyncMock()
    runtime = MessagingRuntime(
        cassandra_session,
        identity,
        None,
        CursorCodec(b"m" * 32),
        object_storage=storage,
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = actor
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    )


async def new_group(client: httpx2.AsyncClient, member: UUID) -> str:
    key = request_key()
    created = await client.post(
        DIALOGUES + "/groups",
        headers=key,
        json={"title": "Media", "initialMemberIds": [str(member)]},
    )
    assert created.status_code == 200
    return DIALOGUES + "/" + key["Idempotency-Key"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_album_retry_after_storage_outage_keeps_the_cassandra_snapshot(
    cassandra_session,
) -> None:
    owner, member = uuid7(), uuid7()
    actor = owner
    object_ids = [str(uuid7()) for _ in range(10)]
    expected_metadata = [
        {
            "objectId": object_id,
            "mediaType": "image/png",
            "sizeBytes": 3,
            "sha256Base64": CHECKSUM,
        }
        for object_id in object_ids
    ]
    expected_metadata[0].update(fileName="Лето.png", asFile=True)
    validation_calls = []
    download_calls = []
    available = False

    def object_storage(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        if request.url.path == OBJECTS + "/validate-use":
            validation_calls.append(body)
            if not available:
                return httpx2.Response(503)
            return httpx2.Response(200, json=expected_metadata)
        download_calls.append((request.url.path, body))
        return httpx2.Response(
            200,
            json={
                "url": "https://minio.invalid/attachment",
                "expiresAt": TICKET_EXPIRY,
            },
        )

    async with httpx2.AsyncClient(
        base_url="http://storage", transport=httpx2.MockTransport(object_storage)
    ) as media_http:
        storage = HTTPObjectStorage(media_http)
        async with messenger(cassandra_session, storage, lambda: actor) as client:
            group = await new_group(client, member)
            messages = group + "/messages"
            body = {"clientMessageId": str(uuid7()), "attachmentIds": object_ids}

            unavailable = await client.post(messages, json=body)
            assert unavailable.status_code == 503
            assert (await client.get(messages)).json()["items"] == []

            available = True
            accepted = await client.post(messages, json=body)
            assert accepted.status_code == 200
            snapshot = accepted.json()["message"]
            assert snapshot["position"] == 1
            assert snapshot["attachmentIds"] == object_ids
            assert snapshot["attachments"] == expected_metadata

        available = False
        async with messenger(cassandra_session, storage, lambda: actor) as client:
            replay = await client.post(messages, json=body)
            assert replay.status_code == 200
            assert replay.json()["message"] == snapshot
            conflict = await client.post(
                messages, json=body | {"attachmentIds": object_ids[::-1]}
            )
            assert conflict.status_code == 409
            assert len(validation_calls) == 2
            assert (
                validation_calls[0]
                == validation_calls[1]
                == {
                    "ownerId": str(owner),
                    "purpose": "message_attachment",
                    "objectIds": object_ids,
                }
            )

            actor = member
            point = messages + "/" + snapshot["messageId"]
            assert (await client.get(point)).json() == snapshot
            unknown = point + "/attachments/" + str(uuid7()) + "/download"
            assert (await client.get(unknown)).status_code == 404
            assert not download_calls
            address = point + "/attachments/" + object_ids[-1] + "/download"
            assert (await client.get(address)).status_code == 200
            assert download_calls == [
                (
                    f"{OBJECTS}/{object_ids[-1]}/download-ticket",
                    {"purpose": "message_attachment"},
                )
            ]

            actor = owner
            removed = await client.delete(
                group + "/members/" + str(member), headers=request_key()
            )
            assert removed.status_code == 204
            actor = member
            assert (await client.get(address)).status_code == 404
            assert len(download_calls) == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_avatar_replacement_keeps_current_link_during_validation_outage(
    cassandra_session,
) -> None:
    owner, member = uuid7(), uuid7()
    current, replacement = str(uuid7()), str(uuid7())
    available = True
    issued = []

    def object_storage(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        assert body["purpose"] == "avatar"
        if request.url.path == OBJECTS + "/validate-use":
            if not available:
                return httpx2.Response(503)
            [object_id] = body["objectIds"]
            assert body["ownerId"] == str(owner)
            assert object_id in (current, replacement)
            return httpx2.Response(
                200,
                json=[
                    {
                        "objectId": object_id,
                        "mediaType": "image/png",
                        "sizeBytes": 3,
                        "sha256Base64": CHECKSUM,
                    }
                ],
            )
        object_id = request.url.path.removeprefix(OBJECTS + "/").removesuffix(
            "/download-ticket"
        )
        issued.append(object_id)
        return httpx2.Response(
            200,
            json={"url": "https://minio.invalid/avatar", "expiresAt": TICKET_EXPIRY},
        )

    async with (
        httpx2.AsyncClient(
            base_url="http://storage", transport=httpx2.MockTransport(object_storage)
        ) as media_http,
        messenger(
            cassandra_session, HTTPObjectStorage(media_http), lambda: owner
        ) as client,
    ):
        group = await new_group(client, member)
        avatar = group + "/avatar"
        download = avatar + "/download"
        original = await client.put(
            avatar, headers=request_key(), json={"objectId": current}
        )
        assert original.status_code == 200
        assert original.json()["avatarObjectId"] == current

        available = False
        key = request_key()
        change = {"objectId": replacement}
        assert (await client.put(avatar, headers=key, json=change)).status_code == 503
        assert (await client.get(download)).status_code == 200
        assert issued == [current]

        available = True
        changed = await client.put(avatar, headers=key, json=change)
        assert changed.status_code == 200
        assert changed.json()["avatarObjectId"] == replacement
        assert changed.json()["version"] == original.json()["version"] + 1
        assert (await client.get(download)).status_code == 200
        assert issued == [current, replacement]

        removed = await client.delete(avatar, headers=request_key())
        assert removed.status_code == 200
        assert removed.json()["avatarObjectId"] is None
        assert (await client.get(download)).status_code == 404
        assert issued == [current, replacement]
