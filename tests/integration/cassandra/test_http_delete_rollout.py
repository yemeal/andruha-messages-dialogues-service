from uuid import uuid7

import httpx2
import pytest

from app.core.messaging import MessagingSettings
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_rollback_to_reader_mode_keeps_tombstone_and_blocks_new_deletes(
    cassandra_session, monkeypatch
):
    monkeypatch.delenv("MESSAGING_MESSAGE_DELETE_ENABLED", raising=False)
    settings = MessagingSettings(_env_file=None)
    assert getattr(settings, "message_delete_enabled", True) is False
    author = uuid7()

    class Identity:
        async def require_registered(self, user_id):
            assert user_id == author

    def client(*, delete_enabled):
        runtime = MessagingRuntime(
            cassandra_session,
            Identity(),
            None,
            CursorCodec(b"b" * 32),
            message_delete_enabled=delete_enabled,
        )
        app = create_app(runtime=runtime)
        app.dependency_overrides[get_actor] = lambda: author
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        )

    root = "/api/v1/dialogues"
    async with client(delete_enabled=True) as enabled:
        card = (await enabled.post(root + "/saved")).json()["dialog"]
        messages = f"{root}/{card['dialogId']}/messages"
        paths = []
        for text in ("Delete before rollback", "Keep in reader mode"):
            sent = await enabled.post(
                messages, json={"clientMessageId": str(uuid7()), "text": text}
            )
            paths.append(f"{messages}/{sent.json()['message']['messageId']}")
        removed = await enabled.delete(
            paths[0], headers={"Idempotency-Key": str(uuid7())}
        )
        assert removed.status_code == 200 and removed.json()["isDeleted"]

    async with client(delete_enabled=False) as reader:
        compact = await reader.get(paths[0], params={"messageView": "tombstones-v1"})
        assert compact.json() == removed.json()
        assert (await reader.get(paths[0])).json()["text"] is None
        denied = await reader.delete(
            paths[1], headers={"Idempotency-Key": str(uuid7())}
        )
        assert denied.status_code == 503
        assert (await reader.get(paths[1])).json()["text"] == "Keep in reader mode"
