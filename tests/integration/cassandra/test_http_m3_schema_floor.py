from shutil import copyfile
from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.persistence.cassandra.schema.runner import SCHEMA, migrate
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_http_starts_and_replays_send_and_ack_on_v006(
    unmigrated_cassandra_session, tmp_path
):
    for version in range(1, 7):
        (source,) = SCHEMA.glob(f"V{version:03d}__*.cql")
        copyfile(source, tmp_path / source.name)
    await migrate(unmigrated_cassandra_session, tmp_path)

    author, reader = uuid7(), uuid7()
    actor = author

    class Identity:
        async def require_registered(self, user_id):
            assert user_id in (author, reader)

    runtime = MessagingRuntime(
        unmigrated_cassandra_session, Identity(), None, CursorCodec(b"s" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: actor
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        ) as client,
    ):
        ready = await client.get("/health/ready")
        assert ready.status_code == 200, ready.text
        root = "/api/v1/dialogues"
        created = await client.post(root + "/direct", json={"peerId": str(reader)})
        assert created.status_code == 201, created.text
        path = root + "/" + created.json()["dialog"]["dialogId"]
        send = {"clientMessageId": str(uuid7()), "text": "Stored on V006"}
        sent = await client.post(path + "/messages", json=send)
        assert sent.status_code == 200, sent.text
        replayed = await client.post(path + "/messages", json=send)
        assert replayed.status_code == 200, replayed.text
        message_id = sent.json()["message"]["messageId"]
        assert replayed.json()["message"]["messageId"] == message_id

        actor = reader
        body = {"kind": "READ", "throughMessageId": message_id}
        acknowledged = await client.post(path + "/receipts", json=body)
        assert acknowledged.status_code == 200, acknowledged.text
        assert acknowledged.json()["changed"] is True
        repeated = await client.post(path + "/receipts", json=body)
        assert repeated.status_code == 200, repeated.text
        assert repeated.json()["changed"] is False
