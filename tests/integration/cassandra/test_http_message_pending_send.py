from uuid import uuid7

import httpx2
import pytest
from cassandra import OperationTimedOut

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_accepted_send_is_readable_and_mutable_before_lookup_exists(
    cassandra_session, monkeypatch
):
    author = uuid7()

    class Identity:
        async def require_registered(self, user_id):
            assert user_id == author

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"p" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: author
    execute = cassandra_session.execute_async

    def interrupt_lookup_projection(query, *args, **kwargs):
        if "INSERT INTO message_lookup" in str(query):
            raise OperationTimedOut()
        return execute(query, *args, **kwargs)

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        root = "/api/v1/dialogues"
        created = await client.post(root + "/saved")
        assert created.status_code == 201
        messages = f"{root}/{created.json()['dialog']['dialogId']}/messages"
        intent = {"clientMessageId": str(uuid7()), "text": "Pending projection"}
        with monkeypatch.context() as fault:
            fault.setattr(
                cassandra_session, "execute_async", interrupt_lookup_projection
            )
            assert (await client.post(messages, json=intent)).status_code == 503

        (accepted,) = (await client.get(messages)).json()["items"]
        path = messages + "/" + accepted["messageId"]
        found = await client.get(path)
        assert found.status_code == 200
        assert found.json() == accepted

        edit_headers = {"Idempotency-Key": str(uuid7()), "If-Match": '"1"'}
        edited = await client.patch(
            path, headers=edit_headers, json={"text": "Updated"}
        )
        assert edited.status_code == 200
        assert (edited.json()["text"], edited.json()["version"]) == ("Updated", 2)
        deleted = await client.delete(path, headers={"Idempotency-Key": str(uuid7())})
        assert deleted.status_code == 200
        assert deleted.json()["isDeleted"]

        await runtime.messages.repair_pending()
        result = await client.get(path, params={"messageView": "tombstones-v1"})
        assert result.json() == deleted.json()
