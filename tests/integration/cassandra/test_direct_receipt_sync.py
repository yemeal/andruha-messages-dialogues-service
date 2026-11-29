from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_direct_sync_resumes_with_both_receipt_checkpoints(cassandra_session):
    author, reader = uuid7(), uuid7()
    actor = author

    class Identity:
        async def require_registered(self, user_id):
            assert user_id in (author, reader)

    app = create_app(
        runtime=MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"r" * 32)
        )
    )
    app.dependency_overrides[get_actor] = lambda: actor
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        root = "/api/v1/dialogues"
        created = await client.post(root + "/direct", json={"peerId": str(reader)})
        assert created.status_code == 201, created.text
        dialog_id = created.json()["dialog"]["dialogId"]
        path = f"{root}/{dialog_id}"
        message_ids = []
        for text in ("First", "Second"):
            sent = await client.post(
                path + "/messages", json={"clientMessageId": str(uuid7()), "text": text}
            )
            assert sent.status_code == 200, sent.text
            message_ids.append(sent.json()["message"]["messageId"])
        sync = root + "/sync"
        receipts_view = {"receiptView": "watermarks-v1"}
        legacy_snapshot = await client.get(sync)
        snapshot = await client.get(sync, params=receipts_view)
        assert legacy_snapshot.status_code == snapshot.status_code == 200

        actor = reader
        delivered = await client.post(
            path + "/receipts",
            json={"kind": "DELIVERED", "throughMessageId": message_ids[1]},
        )
        read = await client.post(
            path + "/receipts",
            json={"kind": "READ", "throughMessageId": message_ids[0]},
        )
        assert delivered.status_code == 200, delivered.text
        assert read.status_code == 200, read.text
        delayed = await client.post(
            path + "/receipts",
            json={"kind": "DELIVERED", "throughMessageId": message_ids[0]},
        )
        assert delayed.status_code == 200, delayed.text
        assert delayed.json() == {
            "changed": False,
            "watermark": read.json()["watermark"],
        }

        actor = author
        legacy = await client.get(
            sync, params={"cursor": legacy_snapshot.json()["cursor"]}
        )
        page = await client.get(
            sync, params={**receipts_view, "cursor": snapshot.json()["cursor"]}
        )
        assert legacy.status_code == page.status_code == 200
        assert legacy.json()["items"] == []
        assert legacy.json()["cursor"] != legacy_snapshot.json()["cursor"]
        first, second = page.json()["items"]
        assert first["type"] == second["type"] == "receipt.watermark_advanced.v1"
        assert first["eventId"] != second["eventId"]
        assert first["receipt"] == delivered.json()["watermark"]
        assert second["receipt"] == read.json()["watermark"]
        assert second["receipt"]["readerId"] == str(reader)
        assert second["receipt"]["statusVersion"] == 3
        assert second["receipt"]["deliveredThrough"] == {
            "messageId": message_ids[1],
            "position": 2,
        }
        assert second["receipt"]["readThrough"] == {
            "messageId": message_ids[0],
            "position": 1,
        }
