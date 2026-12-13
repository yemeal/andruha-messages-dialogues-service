import json
from unittest.mock import AsyncMock
from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.integration
@pytest.mark.asyncio
async def test_preview_uses_only_the_current_message_and_visible_link(
    cassandra_session,
) -> None:
    from test_http_message_media import new_group, request_key

    from app.infrastructure.link_previews import HTTPLinkPreviews

    owner = uuid7()
    calls = []
    card = {"site": "example.org", "title": "Title", "description": "", "cover": None}

    def preview(request: httpx2.Request) -> httpx2.Response:
        calls.append(json.loads(request.content))
        return httpx2.Response(200, json=card)

    async with httpx2.AsyncClient(
        base_url="http://preview", transport=httpx2.MockTransport(preview)
    ) as internal:
        runtime = MessagingRuntime(
            cassandra_session,
            AsyncMock(),
            None,
            CursorCodec(b"m" * 32),
            previews=HTTPLinkPreviews(internal),
        )
        app = create_app(runtime=runtime)
        app.dependency_overrides[get_actor] = lambda: owner
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        ) as client:
            group = await new_group(client, uuid7())
            sent = await client.post(
                group + "/messages",
                json={
                    "clientMessageId": str(uuid7()),
                    "text": "личный текст https://example.net/ https://example.org/a",
                },
            )
            message = sent.json()["message"]["messageId"]
            url = group + "/link-previews/request"
            data = {"messageId": message, "version": 1, "ordinal": 1}
            result = await client.post(url, json=data)
            assert result.status_code == 200
            assert result.json() == card
            removed = await client.delete(
                group + "/messages/" + message,
                headers=request_key() | {"If-Match": '"1"'},
            )
            assert removed.status_code == 200
            assert (await client.post(url, json=data)).status_code == 404
            assert calls == [{"url": "https://example.org/a"}]
