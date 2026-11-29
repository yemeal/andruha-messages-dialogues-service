from uuid import uuid7

import httpx2
import pytest
from cassandra import OperationTimedOut

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_conflicting_retry_does_not_accept_a_reserved_send(
    cassandra_session, monkeypatch
):
    author = uuid7()

    class Identity:
        async def require_registered(self, user_id):
            assert user_id == author

    runtime = MessagingRuntime(
        cassandra_session, Identity(), None, CursorCodec(b"s" * 32)
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: author
    root = "/api/v1/dialogues"
    execute = cassandra_session.execute_async

    def interrupt_acceptance(query, *args, **kwargs):
        if "INSERT INTO canonical_rows" in str(query) and "'send'" in str(query):
            raise OperationTimedOut()
        return execute(query, *args, **kwargs)

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(root + "/saved")
        assert created.status_code == 201
        messages = f"{root}/{created.json()['dialog']['dialogId']}/messages"
        intent = {"clientMessageId": str(uuid7()), "text": "original"}
        with monkeypatch.context() as fault:
            fault.setattr(cassandra_session, "execute_async", interrupt_acceptance)
            assert (await client.post(messages, json=intent)).status_code == 503

        conflict = await client.post(messages, json={**intent, "text": "different"})
        assert conflict.status_code == 409
        assert (await client.get(messages)).json()["items"] == []

        sent = await client.post(messages, json=intent)
        assert sent.status_code == 200
        published = sent.json()["message"]
        assert (published["text"], published["position"]) == ("original", 1)
        assert (await client.get(messages)).json()["items"] == [published]
