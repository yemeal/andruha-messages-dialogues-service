from uuid import uuid7

import httpx2
import pytest

from app.application.exceptions.dependencies import StorageUnavailableError
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_lost_receipt_commit_and_full_journal_preserve_accepted_work(
    cassandra_session, lost_commit_response, monkeypatch
):
    owner, first, second, group = (uuid7() for _ in range(4))
    actor = owner

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, first, second}

    def start():
        runtime = MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"r" * 32)
        )
        monkeypatch.setattr(runtime.groups, "_max_working_commands", 1)
        app = create_app(runtime=runtime)
        app.dependency_overrides[get_actor] = lambda: actor
        return runtime, httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        )

    runtime, client = start()
    root = "/api/v1/dialogues"
    path = f"{root}/{group}"
    async with client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(group)},
            json={
                "title": "Journal cap",
                "initialMemberIds": [str(first), str(second)],
            },
        )
        assert created.status_code == 200, created.text
        sent = await client.post(
            path + "/messages",
            json={"clientMessageId": str(uuid7()), "text": "Stored"},
        )
        assert sent.status_code == 200, sent.text
        message_id = sent.json()["message"]["messageId"]
        readers = f"{path}/messages/{message_id}/readers"
        body = {"kind": "READ", "throughMessageId": message_id}

        execute = cassandra_session.execute_async
        dropped = False
        reached_outbox = False

        def lose_ack_response(query, parameters=None, **kwargs):
            nonlocal dropped
            response = execute(query, parameters, **kwargs)
            if parameters and "group_receipt" in parameters:
                dropped = True
                return lost_commit_response(response)
            return response

        async def interrupt_outbox(events):
            nonlocal reached_outbox
            assert [event.type for event in events] == ["receipt.watermark_advanced.v2"]
            reached_outbox = True
            raise StorageUnavailableError("Outbox unavailable after ACK acceptance")

        actor = first
        with monkeypatch.context() as fault:
            fault.setattr(cassandra_session, "execute_async", lose_ack_response)
            fault.setattr(runtime.messages.outbox, "save_messages", interrupt_outbox)
            interrupted = await client.post(path + "/receipts", json=body)
        assert interrupted.status_code == 503, interrupted.text
        assert dropped and reached_outbox
        actor = second
        blocked = await client.post(path + "/receipts", json=body)
        assert blocked.status_code == 503, blocked.text
        page = await client.get(readers)
        assert page.status_code == 200, page.text
        assert page.json()["items"] == [{"readerId": str(first), "statusVersion": 2}]

    restarted, client = start()
    assert await restarted.messages.repair_pending() >= 1
    assert await restarted.messages.repair_pending() == 0
    async with client:
        retried = await client.post(path + "/receipts", json=body)
        assert retried.status_code == 200, retried.text
        assert retried.json()["changed"] is True
        page = await client.get(readers)
        assert page.status_code == 200, page.text
        assert page.json()["items"] == [
            {"readerId": str(member), "statusVersion": 2}
            for member in sorted((first, second))
        ]
