import os
from contextlib import asynccontextmanager
from json import dumps
from uuid import UUID, uuid7

import httpx2
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key

from app.application.dto.base import BaseDTO
from app.application.dto.messages import MessageSnapshotDTO
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


class PreReceiptSyncEntry(BaseDTO):
    group_scoped: bool = False
    sequence: int
    event_id: UUID
    type: str
    dialog_id: UUID
    message: MessageSnapshotDTO | None


@pytest.mark.asyncio
async def test_receipt_rollout_keeps_legacy_data_readable_and_can_disable_writes(
    cassandra_session, monkeypatch, tmp_path
):
    author, reader = uuid7(), uuid7()
    actor = author
    cursor_key = b"w" * 32

    class Identity:
        async def require_registered(self, user_id):
            assert user_id in (author, reader)

    initial = create_app(
        runtime=MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(cursor_key)
        )
    )
    initial.dependency_overrides[get_actor] = lambda: actor
    root = "/api/v1/dialogues"
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=initial), base_url="http://messages"
    ) as client:
        created = await client.post(root + "/direct", json={"peerId": str(reader)})
        assert created.status_code == 201, created.text
        path = root + "/" + created.json()["dialog"]["dialogId"]
        message_ids = []
        for message_text in ("First", "Second"):
            sent = await client.post(
                path + "/messages",
                json={"clientMessageId": str(uuid7()), "text": message_text},
            )
            assert sent.status_code == 200, sent.text
            message_ids.append(sent.json()["message"]["messageId"])

    public_key = tmp_path / "public.pem"
    public_key.write_bytes(
        generate_private_key(public_exponent=65537, key_size=2048)
        .public_key()
        .public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    key_file = tmp_path / "cursor.key"
    key_file.write_bytes(cursor_key)
    for name, value in {
        "MESSAGING_ENABLED": "true",
        "MESSAGING_IDENTITY_SERVICE_TOKEN": "local-test",
        "MESSAGING_CURSOR_KEY_FILE": str(key_file),
        "JWT_PUBLIC_KEYS": dumps({"test": str(public_key)}),
        "CQLTRACK_KEYSPACE": cassandra_session.keyspace,
        "CQLTRACK_CONTACT_POINTS": os.environ["MESSAGES_TEST_CASSANDRA_HOST"],
        "CQLTRACK_PORT": os.environ["MESSAGES_TEST_CASSANDRA_PORT"],
    }.items():
        monkeypatch.setenv(name, value)

    @asynccontextmanager
    async def start(enabled):
        monkeypatch.setenv("MESSAGING_RECEIPT_WRITES_ENABLED", enabled)
        app = create_app()
        app.dependency_overrides[get_actor] = lambda: actor
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://messages"
            ) as client,
        ):
            ready = await client.get("/health/ready")
            assert ready.status_code == 200, ready.text
            yield client

    actor = reader
    first = {"kind": "READ", "throughMessageId": message_ids[0]}
    async with start("false") as client:
        response = await client.post(path + "/receipts", json=first)
        assert response.status_code == 503, response.text
        assert response.json()["code"] == "temporarily_unavailable"
    rows = cassandra_session.execute(
        "SELECT payload FROM user_sync WHERE user_id=%s AND bucket=0", (author,)
    )
    entries = [PreReceiptSyncEntry.model_validate_json(row["payload"]) for row in rows]
    assert [entry.type for entry in entries] == [
        "dialog.created",
        "message.persisted.v1",
        "message.persisted.v1",
    ]

    async with start("true") as client:
        response = await client.post(path + "/receipts", json=first)
        assert response.status_code == 200, response.text
        assert response.json()["changed"] is True

    async with start("false") as client:
        rejected = await client.post(
            path + "/receipts",
            json={"kind": "READ", "throughMessageId": message_ids[1]},
        )
        assert rejected.status_code == 503, rejected.text
        actor = author
        legacy = await client.get(root + "/sync")
        assert legacy.status_code == 200, legacy.text
        assert all("receipt" not in entry for entry in legacy.json()["items"])
        receipt_view = await client.get(
            root + "/sync", params={"receiptView": "watermarks-v1"}
        )
        assert receipt_view.status_code == 200, receipt_view.text
        [saved] = [
            entry["receipt"]
            for entry in receipt_view.json()["items"]
            if "receipt" in entry
        ]
        assert saved == response.json()["watermark"]
