from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx2

from app.application.ports.queries.link_previews import (
    LinkPreview,
    PreviewUnavailableError,
)
from app.core.messaging import MessagingSettings


class HTTPLinkPreviews:
    def __init__(self, client: httpx2.AsyncClient) -> None:
        self._client = client

    async def get(self, url: str) -> LinkPreview:
        try:
            result = await self._client.post("/internal/v1/previews", json={"url": url})
            if result.status_code != 200:
                raise PreviewUnavailableError()
            return LinkPreview.model_validate_json(result.content)
        except (httpx2.HTTPError, ValueError) as error:
            raise PreviewUnavailableError() from error


@asynccontextmanager
async def preview_connection(
    settings: MessagingSettings,
) -> AsyncIterator[HTTPLinkPreviews | None]:
    if not settings.link_preview_url:
        yield None
        return
    token = settings.link_preview_service_token.get_secret_value()
    if not token.strip():
        raise ValueError(
            "MESSAGING_LINK_PREVIEW_SERVICE_TOKEN is required for previews"
        )
    async with httpx2.AsyncClient(
        base_url=settings.link_preview_url,
        timeout=6,
        trust_env=False,
        headers={"X-Service-Token": token},
    ) as client:
        yield HTTPLinkPreviews(client)
