from uuid import uuid7

import httpx2
import pytest
from cassandra import OperationTimedOut

from app.application.exceptions.dependencies import StorageUnavailableError
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_unavailable_direct_ack_leaves_other_receipts_and_send_recoverable(
    cassandra_session, monkeypatch
):
    blocked_author, author, reader, group = (uuid7() for _ in range(4))
    actor = author

    class Identity:
        async def require_registered(self, user_id):
            assert user_id in (blocked_author, author, reader)

        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {author, reader}

    def start():
        runtime = MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"i" * 32)
        )
        app = create_app(runtime=runtime)
        app.dependency_overrides[get_actor] = lambda: actor
        return runtime, httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        )

    root = "/api/v1/dialogues"
    runtime, client = start()
    blocked_event = None

    async def pause_receipt(events):
        nonlocal blocked_event
        assert len(events) == 1
        if events[0].key == str(blocked_author):
            blocked_event = events[0].id
        raise StorageUnavailableError("Recovery queue is full")

    async with client:
        for actor in (blocked_author, author):
            created = await client.post(root + "/direct", json={"peerId": str(reader)})
            assert created.status_code == 201, created.text
            path = root + "/" + created.json()["dialog"]["dialogId"]
            if actor == blocked_author:
                blocked_path = path
            else:
                direct_path = path
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(group)},
            json={"title": "Recovery", "initialMemberIds": [str(reader)]},
        )
        assert created.status_code == 200, created.text
        group_path = f"{root}/{group}"
        for path, actor in (
            (blocked_path, blocked_author),
            (direct_path, author),
            (group_path, author),
        ):
            sent = await client.post(
                path + "/messages",
                json={"text": "Stored", "clientMessageId": str(uuid7())},
            )
            assert sent.status_code == 200, sent.text
            actor = reader
            with monkeypatch.context() as fault:
                fault.setattr(runtime.messages.outbox, "save_messages", pause_receipt)
                ack = await client.post(
                    path + "/receipts",
                    json={
                        "kind": "READ",
                        "throughMessageId": sent.json()["message"]["messageId"],
                    },
                )
            assert ack.status_code == 503, ack.text

        actor = author
        execute = cassandra_session.execute_async

        def pause_send(query, *args, **kwargs):
            if "INSERT INTO canonical_rows" in str(query) and "'send'" in str(query):
                raise OperationTimedOut()
            return execute(query, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(cassandra_session, "execute_async", pause_send)
            send = await client.post(
                direct_path + "/messages",
                json={"text": "Queued SEND", "clientMessageId": str(uuid7())},
            )
        assert send.status_code == 503, send.text

    assert blocked_event is not None
    restarted, client = start()
    save = restarted.messages.outbox.save_messages

    async def pause_only_blocked_receipt(events):
        if any(event.id == blocked_event for event in events):
            raise StorageUnavailableError("Recovery queue is full")
        await save(events)

    with monkeypatch.context() as fault:
        fault.setattr(
            restarted.messages.outbox, "save_messages", pause_only_blocked_receipt
        )
        await restarted.messages.repair_pending()
    assert await restarted.messages.outbox.get(blocked_event) is None

    dialog_ids = {direct_path.rsplit("/", 1)[-1], str(group)}
    async with client:
        sync = await client.get(
            root + "/sync", params={"view": "groups-v1", "receiptView": "watermarks-v1"}
        )
        assert sync.status_code == 200, sync.text
        assert {
            item["receipt"]["dialogId"]
            for item in sync.json()["items"]
            if item.get("receipt") is not None
        } == dialog_ids
        history = await client.get(direct_path + "/messages")
        assert history.status_code == 200, history.text
        assert {message["text"] for message in history.json()["items"]} == {
            "Stored",
            "Queued SEND",
        }

    assert await restarted.messages.repair_pending() == 1
    assert await restarted.messages.outbox.get(blocked_event) is not None
    assert await restarted.messages.repair_pending() == 0
