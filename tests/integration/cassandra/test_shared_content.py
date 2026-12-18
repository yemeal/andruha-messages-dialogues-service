from uuid import uuid7

import httpx2
import pytest

from app.infrastructure.object_storage import HTTPObjectStorage


@pytest.mark.integration
@pytest.mark.asyncio
async def test_shared_files_use_original_order_and_current_membership(
    cassandra_session,
) -> None:
    from test_http_message_media import CHECKSUM, messenger, new_group, request_key

    owner, member = uuid7(), uuid7()
    actor = owner
    ids = [str(uuid7()) for _ in range(3)]
    metadata = [
        {
            "objectId": object_id,
            "mediaType": "image/png",
            "sizeBytes": 3,
            "sha256Base64": CHECKSUM,
            "fileName": f"кадр-{index}.png",
            "asFile": index != 1,
        }
        for index, object_id in enumerate(ids)
    ]

    async with httpx2.AsyncClient(
        base_url="http://storage",
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=metadata)),
    ) as media_http:
        storage = HTTPObjectStorage(media_http)
        async with messenger(cassandra_session, storage, lambda: actor) as client:
            group = await new_group(client, member)
            accepted = await client.post(
                group + "/messages",
                json={"clientMessageId": str(uuid7()), "attachmentIds": ids},
            )
            assert accepted.status_code == 200
            actor = member
            url = group + "/shared?type=file&limit=1"
            page = await client.get(url)
            assert page.status_code == 200
            first = page.json()["items"]
            assert [item["attachment"]["objectId"] for item in first] == [ids[0]]
            assert first[0]["messageId"] == accepted.json()["message"]["messageId"]
            cursor = page.json()["nextCursor"]
            assert cursor
            more = await client.get(url + "&cursor=" + cursor)
            assert [i["attachment"]["objectId"] for i in more.json()["items"]] == [
                ids[2]
            ]
            wrong = group + "/shared?type=media&cursor=" + cursor
            assert (await client.get(wrong)).status_code == 400
            actor = owner
            removed = await client.delete(
                group + "/members/" + str(member), headers=request_key()
            )
            assert removed.status_code == 204
            actor = member
            assert (await client.get(url + "&cursor=" + cursor)).status_code == 404


@pytest.mark.integration
@pytest.mark.asyncio
async def test_shared_links_follow_edits_and_deletions(cassandra_session) -> None:
    from test_http_message_media import messenger, new_group, request_key

    owner = uuid7()
    async with httpx2.AsyncClient(base_url="http://storage") as http:
        storage = HTTPObjectStorage(http)
        async with messenger(cassandra_session, storage, lambda: owner) as client:
            group = await new_group(client, uuid7())
            urls = group + "/shared?type=link"
            sent = await client.post(
                group + "/messages",
                json={"clientMessageId": str(uuid7()), "text": "пока без ссылки"},
            )
            point = group + "/messages/" + sent.json()["message"]["messageId"]
            edited = await client.patch(
                point,
                headers=request_key() | {"If-Match": '"1"'},
                json={"text": "см. (https://example.org/a_(b)), www.example.ru."},
            )
            assert edited.status_code == 200
            page = await client.get(urls)
            assert page.status_code == 200
            assert [item["url"] for item in page.json()["items"]] == [
                "https://example.org/a_(b)",
                "https://www.example.ru/",
            ]
            removed = await client.delete(
                point, headers=request_key() | {"If-Match": '"2"'}
            )
            assert removed.status_code == 200
            assert (await client.get(urls)).json()["items"] == []
