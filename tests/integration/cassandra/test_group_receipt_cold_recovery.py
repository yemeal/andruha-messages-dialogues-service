import asyncio
from datetime import timedelta
from itertools import batched
from uuid import uuid7

import httpx2
import pytest

from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.ports.persistence.models import GroupCreationIntent
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.aggregates.message import Message
from app.domain.clock import utc_now
from app.domain.limits import MAX_GROUP_MEMBERS
from app.domain.value_objects.client_message_id import ClientMessageId
from app.domain.value_objects.message_content import MessageContent
from app.domain.value_objects.message_position import MessagePosition
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.persistence.cassandra.repositories.group_commands import (
    CassandraGroupCommands,
)
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_large_group_resumes_covered_author_fanout_after_a_partial_failure(
    cassandra_session, monkeypatch
):
    owner, second, third, reader = (uuid7() for _ in range(4))
    extras = tuple(uuid7() for _ in range(MAX_GROUP_MEMBERS - 4))
    now = utc_now()
    group = GroupDialog.create(
        owner_id=owner,
        title="Long history",
        initial_members=(second, third, reader, *extras),
        now=now,
    )
    actor = reader

    def start():
        cursors = CursorCodec(b"r" * 32)
        runtime = MessagingRuntime(cassandra_session, None, None, cursors)
        app = create_app(runtime=runtime)
        app.dependency_overrides[get_actor] = lambda: actor
        return runtime, httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        )

    runtime, client = start()
    # Seed an already materialized V006 history without generating old send events.
    await CassandraGroupCommands(runtime.session).create_or_get_group(
        group,
        command_id=group.id,
        intent=GroupCreationIntent(owner, group.title, group.members - {owner}, None),
    )
    history = tuple(
        Message.create(
            dialog_id=group.id,
            sender_id=second if pos == 257 else (third if pos == 401 else owner),
            client_message_id=ClientMessageId.generate(),
            content=MessageContent.from_text("Existing history"),
            position=MessagePosition(dialog_id=group.id, value=pos),
            now=now,
        )
        for pos in range(1, 402)
    )
    for batch in batched(history, 16, strict=False):
        await asyncio.gather(*(runtime.views.store_message(item) for item in batch))
    await runtime.session.execute(
        "UPDATE canonical_rows SET last_position=%s WHERE dialog_id=%s AND row_key='state'",
        (len(history), group.id),
    )

    event_type = "receipt.watermark_advanced.v2"
    save = runtime.messages.outbox.save_messages

    async def interrupt_outbox(messages):
        if any(
            item.type == event_type and item.key == str(second) for item in messages
        ):
            raise StorageUnavailableError("Outbox publication interrupted")
        await save(messages)

    root = "/api/v1/dialogues"
    path = f"{root}/{group.id}"
    body = {"kind": "READ", "throughMessageId": str(history[-1].id)}
    async with client:
        with monkeypatch.context() as fault:
            fault.setattr(runtime.messages.outbox, "save_messages", interrupt_outbox)
            response = await client.post(path + "/receipts", json=body)
        assert response.status_code == 503, response.text
        actor = owner
        readers = await client.get(path + f"/messages/{history[0].id}/readers")
        assert readers.status_code == 200, readers.text
        assert readers.json()["items"] == [
            {"readerId": str(reader), "statusVersion": 2}
        ]

    restarted, client = start()
    attempted = []
    save_from_restart = restarted.messages.outbox.save_messages

    async def record_recovery(messages):
        attempted.extend(item.key for item in messages if item.type == event_type)
        await save_from_restart(messages)

    monkeypatch.setattr(restarted.messages.outbox, "save_messages", record_recovery)
    assert await restarted.messages.repair_pending() == 1
    assert await restarted.messages.repair_pending() == 0
    assert attempted == [str(second), str(third)]

    async with client:
        actor = reader
        repeated = await client.post(path + "/receipts", json=body)
        assert repeated.status_code == 200, repeated.text
        assert repeated.json()["changed"] is False
        actor = owner
        page = await client.get(
            path + "/messages", params={"limit": 1, "receiptView": "watermarks-v1"}
        )
        assert page.status_code == 200, page.text
        assert page.json()["items"][0]["deliveryStatus"] == "READ"

    claimed_at = utc_now()
    events = await restarted.messages.outbox.claim_batch(
        owner_token=uuid7(),
        claimed_at=claimed_at,
        claim_expires_at=claimed_at + timedelta(minutes=1),
        limit=10,
    )
    assert len(events) == 3
    assert {item.key for item in events} == {str(owner), str(second), str(third)}
    assert {item.type for item in events} == {event_type}
    assert {item.payload["payload"]["statusVersion"] for item in events} == {2}
