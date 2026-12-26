"""Межсервисный клиент Object Storage для вложений и аватаров."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx2
from pydantic import AwareDatetime, BaseModel, ConfigDict, TypeAdapter

from app.application.dto.attachments import AttachmentSnapshotDTO
from app.application.ports.objects.attachments import (
    AttachmentRelease,
    AttachmentsUnavailableError,
    MediaDownload,
    MediaPurpose,
    MediaVariant,
    ObjectNotUsableError,
    VariantPendingError,
    VariantUnavailableError,
)
from app.core.messaging import MessagingSettings
from app.domain.value_objects.group_profile import FileBanner, MediaCrop
from app.domain.value_objects.message_content import AttachmentSnapshot
from app.domain.value_objects.object_id import ObjectId

_SNAPSHOTS = TypeAdapter(tuple[AttachmentSnapshotDTO, ...])


class DownloadResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    expiresAt: AwareDatetime


class BannerValidation(BaseModel):
    ready: Literal[True]
    crop: MediaCrop


class HTTPObjectStorage:
    def __init__(
        self,
        client: httpx2.AsyncClient,
        *,
        purpose: MediaPurpose = MediaPurpose.ATTACHMENT,
    ) -> None:
        self._client = client
        self._purpose = purpose

    def avatars(self) -> HTTPObjectStorage:
        return HTTPObjectStorage(self._client, purpose=MediaPurpose.AVATAR)

    async def verify_banner(
        self, owner_id: UUID, source_id: UUID, banner: FileBanner
    ) -> MediaCrop:
        response = await self._post(
            "validate-profile-banner",
            {
                "ownerId": str(owner_id),
                "sourceObjectId": str(source_id),
                "objectId": str(banner.object_id),
                "posterId": str(banner.poster_id),
            },
        )
        try:
            return BannerValidation.model_validate_json(response.content).crop
        except ValueError as error:
            raise AttachmentsUnavailableError() from error

    async def require_ready(
        self,
        sender_id: UUID,
        attachments: tuple[ObjectId, ...],
        *,
        client_message_id: UUID | None = None,
    ) -> tuple[AttachmentSnapshot, ...]:
        ids = tuple(item.value for item in attachments)
        response = await self._post(
            "validate-use",
            {
                "ownerId": str(sender_id),
                "purpose": self._purpose.value,
                "objectIds": [str(object_id) for object_id in ids],
            },
            client_message_id=client_message_id,
        )
        try:
            snapshots = _SNAPSHOTS.validate_json(response.content)
            if tuple(item.object_id for item in snapshots) != ids:
                raise ValueError("unexpected object ids")
            return tuple(
                AttachmentSnapshot.model_validate(item, from_attributes=True)
                for item in snapshots
            )
        except ValueError as error:
            raise AttachmentsUnavailableError() from error

    async def release(self, request: AttachmentRelease) -> None:
        await self._post(
            "release-use",
            {
                "ownerId": str(request.owner_id),
                "clientMessageId": str(request.client_message_id),
                "objectIds": [str(item) for item in request.object_ids],
            },
        )

    async def create_download(
        self,
        object_id: UUID,
        purpose: MediaPurpose,
        variant: MediaVariant = MediaVariant.ORIGINAL,
    ) -> MediaDownload:
        payload: dict[str, str | list[str]] = {"purpose": purpose.value}
        if variant != MediaVariant.ORIGINAL:
            payload["variant"] = variant.value
        response = await self._post(f"{object_id}/download-ticket", payload)
        try:
            ticket = DownloadResponse.model_validate_json(response.content)
            url = urlsplit(ticket.url)
            if url.scheme not in {"http", "https"} or not url.hostname or url.username:
                raise ValueError("invalid storage URL")
        except ValueError as error:
            raise AttachmentsUnavailableError() from error
        return MediaDownload(url=ticket.url, expires_at=ticket.expiresAt)

    async def _post(
        self,
        path: str,
        payload: dict[str, str | list[str]],
        *,
        client_message_id: UUID | None = None,
    ) -> httpx2.Response:
        headers = (
            {"X-Client-Message-Id": str(client_message_id)} if client_message_id else {}
        )
        try:
            response = await self._client.post(
                f"/internal/v1/objects/{path}", json=payload, headers=headers
            )
        except httpx2.RequestError as error:
            raise AttachmentsUnavailableError() from error
        if response.status_code == 404:
            raise ObjectNotUsableError()
        if "variant" in payload and response.status_code in {409, 422}:
            try:
                body = response.json()
            except ValueError as error:
                raise AttachmentsUnavailableError() from error
            code = body.get("code") if isinstance(body, dict) else None
            if response.status_code == 409 and code == "storage.variant_pending":
                raise VariantPendingError()
            if response.status_code == 422 and code == "storage.variant_unavailable":
                raise VariantUnavailableError()
        if response.status_code != 200:
            raise AttachmentsUnavailableError()
        return response


@asynccontextmanager
async def object_storage_connection(
    settings: MessagingSettings,
) -> AsyncIterator[HTTPObjectStorage | None]:
    if not settings.object_storage_url:
        yield None
        return
    token = settings.object_storage_service_token.get_secret_value()
    if not token.strip():
        raise ValueError("MESSAGING_OBJECT_STORAGE_SERVICE_TOKEN is required for media")
    async with httpx2.AsyncClient(
        base_url=settings.object_storage_url,
        timeout=2,
        trust_env=False,
        headers={"X-Service-Token": token},
    ) as client:
        yield HTTPObjectStorage(client)
