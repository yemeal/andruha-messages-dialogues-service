from datetime import timedelta
from uuid import uuid7

import httpx2
import pytest
from cassandra import OperationTimedOut

from app.domain.clock import utc_now
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_restart_repairs_stale_edit_and_partial_delete_without_leaking_body(
    cassandra_session, monkeypatch
):
    author = uuid7()
    root = "/api/v1/dialogues"
    cursors = CursorCodec(b"c" * 32)

    class Identity:
        async def require_registered(self, user_id):
            assert user_id == author

    def start():
        runtime = MessagingRuntime(cassandra_session, Identity(), None, cursors)
        app = create_app(runtime=runtime)
        app.dependency_overrides[get_actor] = lambda: author
        client = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        )
        return runtime, client

    _, client = start()
    execute = cassandra_session.execute_async

    def fail_projection(table):
        def interrupted(query, *args, **kwargs):
            if f"UPDATE {table} SET payload" in str(query):
                raise OperationTimedOut()
            return execute(query, *args, **kwargs)

        return interrupted

    async with client:
        created = await client.post(root + "/saved")
        assert created.status_code == 201
        dialog_id = created.json()["dialog"]["dialogId"]
        messages = f"{root}/{dialog_id}/messages"
        sent = await client.post(
            messages, json={"text": "before", "clientMessageId": str(uuid7())}
        )
        assert sent.status_code == 200
        original = sent.json()["message"]
        point = messages + "/" + original["messageId"]
        edit_id, delete_id = uuid7(), uuid7()
        edit = {"Idempotency-Key": str(edit_id), "If-Match": '"1"'}
        delete = {"Idempotency-Key": str(delete_id)}
        with monkeypatch.context() as fault:
            fault.setattr(
                cassandra_session, "execute_async", fail_projection("message_history")
            )
            response = await client.patch(point, headers=edit, json={"text": "stale"})
            assert response.status_code == 503
        pending = (await client.get(point)).json()
        assert (pending["text"], pending["version"]) == ("stale", 2)
        pending_sync = (await client.get(root + "/sync")).json()["items"]
        assert [
            item["message"] for item in pending_sync if item["message"] is not None
        ] == [pending]
        with monkeypatch.context() as fault:
            fault.setattr(
                cassandra_session, "execute_async", fail_projection("message_lookup")
            )
            response = await client.delete(point, headers=delete)
            assert response.status_code == 503
        tombstone = {
            "dialogId": dialog_id,
            "messageId": original["messageId"],
            "position": 1,
            "version": 3,
            "isDeleted": True,
        }
        view = {"messageView": "tombstones-v1"}
        redacted = {**pending, "text": None, "attachmentIds": [], "version": 3}
        assert (await client.get(point)).json() == redacted
        assert (await client.get(point, params=view)).json() == tombstone
        before = (await client.get(root + "/sync", params=view)).json()["items"]
        assert [item["message"] for item in before if item["message"]] == [tombstone]

    restarted, client = start()
    async with client:
        assert await restarted.messages.repair_pending() == 2
        assert await restarted.messages.repair_pending() == 0
        assert (await client.get(point, params=view)).json() == tombstone
        assert (await client.get(messages, params=view)).json()["items"] == [tombstone]
        replay = await client.patch(point, headers=edit, json={"text": "stale"})
        assert replay.json() == tombstone
        sync = (await client.get(root + "/sync", params=view)).json()["items"]
        assert [item["message"] for item in sync if item["message"]] == [tombstone] * 3

    now = utc_now()
    events = await restarted.messages.outbox.claim_batch(
        owner_token=uuid7(),
        claimed_at=now,
        claim_expires_at=now + timedelta(seconds=60),
        limit=20,
    )
    changes = {
        event.type: event for event in events if event.type != "message.persisted.v1"
    }
    assert set(changes) == {"message.edited.v1", "message.deleted.v1"}
    assert {event.payload["correlationId"] for event in changes.values()} == {
        str(edit_id),
        str(delete_id),
    }
    assert {str(event.id) for event in changes.values()} == {
        item["eventId"] for item in sync if item["type"] in changes
    }
