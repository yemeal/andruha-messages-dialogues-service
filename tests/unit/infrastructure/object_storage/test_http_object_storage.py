import json
from datetime import UTC, datetime
from uuid import UUID

import httpx2
import pytest

from app.application.ports.objects.attachments import (
    AttachmentsUnavailableError,
    MediaPurpose,
    ObjectNotUsableError,
)
from app.domain.value_objects.object_id import ObjectId
from app.infrastructure.object_storage import HTTPObjectStorage

OWNER_ID = UUID(int=1)
FIRST_ID = UUID(int=2)
SECOND_ID = UUID(int=3)
CHECKSUM = "ungWv48Bz+pBQUDeXa4iI7ADYaOWF3qctBD/YfIAFa0="
EXPIRY = "2026-12-13T04:05:00Z"
SIGNED_URL = "https://minio.invalid/media/document"


def descriptor(object_id: UUID) -> dict[str, str | int]:
    return {
        "objectId": str(object_id),
        "mediaType": "application/pdf",
        "sizeBytes": 3,
        "sha256Base64": CHECKSUM,
    }


@pytest.mark.asyncio
async def test_storage_batch_preserves_order_and_optional_display_metadata() -> None:
    first = descriptor(FIRST_ID) | {"fileName": "Отчёт.pdf", "asFile": True}
    second = descriptor(SECOND_ID)

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert request.url.path == "/internal/v1/objects/validate-use"
        assert json.loads(request.content) == {
            "ownerId": str(OWNER_ID),
            "purpose": "message_attachment",
            "objectIds": [str(FIRST_ID), str(SECOND_ID)],
        }
        return httpx2.Response(200, json=[first, second])

    async with httpx2.AsyncClient(
        base_url="http://storage", transport=httpx2.MockTransport(respond)
    ) as client:
        snapshots = await HTTPObjectStorage(client).require_ready(
            OWNER_ID, (ObjectId(value=FIRST_ID), ObjectId(value=SECOND_ID))
        )

    assert [
        (item.object_id, item.file_name, item.as_file, item.sha256_base64)
        for item in snapshots
    ] == [
        (FIRST_ID, "Отчёт.pdf", True, CHECKSUM),
        (SECOND_ID, None, False, CHECKSUM),
    ]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param([descriptor(SECOND_ID), descriptor(FIRST_ID)], id="reordered"),
        pytest.param([descriptor(FIRST_ID)], id="partial"),
        pytest.param([descriptor(FIRST_ID), descriptor(FIRST_ID)], id="duplicate"),
        pytest.param([descriptor(FIRST_ID), descriptor(OWNER_ID)], id="unexpected-id"),
        pytest.param(
            [descriptor(FIRST_ID), descriptor(SECOND_ID) | {"sha256Base64": "invalid"}],
            id="invalid-checksum",
        ),
        pytest.param(
            [descriptor(FIRST_ID), descriptor(SECOND_ID) | {"sizeBytes": 0}],
            id="empty-object",
        ),
    ],
)
@pytest.mark.asyncio
async def test_storage_batch_is_all_or_nothing(body) -> None:
    async with httpx2.AsyncClient(
        base_url="http://storage",
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=body)),
    ) as client:
        with pytest.raises(AttachmentsUnavailableError):
            await HTTPObjectStorage(client).require_ready(
                OWNER_ID, (ObjectId(value=FIRST_ID), ObjectId(value=SECOND_ID))
            )


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (404, ObjectNotUsableError),
        (401, AttachmentsUnavailableError),
        (429, AttachmentsUnavailableError),
        (503, AttachmentsUnavailableError),
    ],
)
@pytest.mark.asyncio
async def test_storage_maps_unusable_objects_separately_from_service_failures(
    status: int, error: type[Exception]
) -> None:
    async with httpx2.AsyncClient(
        base_url="http://storage",
        transport=httpx2.MockTransport(lambda _: httpx2.Response(status)),
    ) as client:
        storage = HTTPObjectStorage(client).avatars()
        with pytest.raises(error):
            await storage.require_ready(OWNER_ID, (ObjectId(value=FIRST_ID),))


@pytest.mark.asyncio
async def test_storage_timeout_remains_retryable() -> None:
    def timeout(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("test timeout", request=request)

    async with httpx2.AsyncClient(
        base_url="http://storage", transport=httpx2.MockTransport(timeout)
    ) as client:
        with pytest.raises(AttachmentsUnavailableError):
            await HTTPObjectStorage(client).require_ready(
                OWNER_ID, (ObjectId(value=FIRST_ID),)
            )


@pytest.mark.asyncio
async def test_avatar_download_binds_the_requested_object_and_purpose() -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert request.url.path == f"/internal/v1/objects/{FIRST_ID}/download-ticket"
        assert json.loads(request.content) == {"purpose": "avatar"}
        return httpx2.Response(200, json={"url": SIGNED_URL, "expiresAt": EXPIRY})

    async with httpx2.AsyncClient(
        base_url="http://storage", transport=httpx2.MockTransport(respond)
    ) as client:
        ticket = await HTTPObjectStorage(client).create_download(
            FIRST_ID, MediaPurpose.AVATAR
        )

    assert ticket.url == SIGNED_URL
    assert ticket.expires_at == datetime(2026, 12, 13, 4, 5, tzinfo=UTC)


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(
            {"url": "/media/document", "expiresAt": EXPIRY}, id="relative-url"
        ),
        pytest.param(
            {"url": "ftp://minio.invalid/file", "expiresAt": EXPIRY},
            id="unsupported-url-scheme",
        ),
        pytest.param(
            {"url": SIGNED_URL, "expiresAt": "2026-12-13T04:05:00"},
            id="missing-timezone",
        ),
        pytest.param({"url": SIGNED_URL}, id="missing-expiry"),
    ],
)
@pytest.mark.asyncio
async def test_storage_download_rejects_incomplete_or_invalid_tickets(response) -> None:
    async with httpx2.AsyncClient(
        base_url="http://storage",
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=response)),
    ) as client:
        with pytest.raises(AttachmentsUnavailableError):
            await HTTPObjectStorage(client).create_download(
                FIRST_ID, MediaPurpose.ATTACHMENT
            )
