from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_receipts_require_current_access_and_an_incoming_message(
    cassandra_session,
):
    author, reader, outsider = uuid7(), uuid7(), uuid7()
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
        direct = await client.post(root + "/direct", json={"peerId": str(reader)})
        saved = await client.post(root + "/saved")
        assert direct.status_code == saved.status_code == 201
        direct_path = f"{root}/{direct.json()['dialog']['dialogId']}"
        saved_path = f"{root}/{saved.json()['dialog']['dialogId']}"
        sent = await client.post(
            direct_path + "/messages",
            json={"clientMessageId": str(uuid7()), "text": "Incoming to the reader"},
        )
        assert sent.status_code == 200, sent.text
        body = {
            "kind": "READ",
            "throughMessageId": sent.json()["message"]["messageId"],
        }

        own = await client.post(direct_path + "/receipts", json=body)
        unavailable = await client.post(saved_path + "/receipts", json=body)
        assert own.status_code == unavailable.status_code == 403
        assert own.json()["code"] == "receipt_requires_incoming_message"
        assert unavailable.json()["code"] == "receipts_not_supported"

        actor = outsider
        missing = await client.post(f"{root}/{uuid7()}/receipts", json=body)
        forbidden = await client.post(direct_path + "/receipts", json=body)
        private_saved = await client.post(saved_path + "/receipts", json=body)
        assert missing.status_code == 404
        assert forbidden.status_code == private_saved.status_code == 404
        assert missing.json() == forbidden.json() == private_saved.json()

        actor = reader
        spoofed = await client.post(
            direct_path + "/receipts", json={**body, "readerId": str(author)}
        )
        assert spoofed.status_code == 422
        read = await client.post(direct_path + "/receipts", json=body)
        assert read.status_code == 200, read.text
        watermark = read.json()["watermark"]
        assert watermark["readerId"] == str(reader)
        assert watermark["statusVersion"] == 2
        assert (
            watermark["readThrough"]
            == watermark["deliveredThrough"]
            == {
                "messageId": body["throughMessageId"],
                "position": 1,
            }
        )
