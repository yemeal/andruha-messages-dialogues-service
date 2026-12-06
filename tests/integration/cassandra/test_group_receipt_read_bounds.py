import asyncio
from itertools import batched
from uuid import UUID, uuid7

import httpx2
import pytest

from app.application.ports.persistence.models import GroupCreationIntent
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.aggregates.message import Message
from app.domain.aggregates.receipt_watermark import ReceiptWatermark
from app.domain.clock import utc_now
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
async def test_readers_empty_page_and_batched_history_for_thousand_member_group(
    cassandra_session, monkeypatch
):
    author = UUID(int=1, version=7)
    members = tuple(UUID(int=value, version=7) for value in range(2, 1001))
    reader = members[-1]
    now = utc_now()
    group = GroupDialog.create(
        owner_id=author, title="Large group", initial_members=members, now=now
    )
    runtime = MessagingRuntime(cassandra_session, None, None, CursorCodec(b"t" * 32))
    await CassandraGroupCommands(runtime.session).create_or_get_group(
        group,
        command_id=group.id,
        intent=GroupCreationIntent(author, group.title, frozenset(members), None),
    )
    history = tuple(
        Message.create(
            dialog_id=group.id,
            sender_id=sender,
            client_message_id=ClientMessageId.from_uuid(uuid7()),
            content=MessageContent.from_text("Stored"),
            position=MessagePosition(dialog_id=group.id, value=position),
            now=now,
        )
        for position, sender in enumerate((author, author, reader, author), start=1)
    )
    for message in history:
        await runtime.views.store_message(message)
    await runtime.session.execute(
        "UPDATE canonical_rows SET last_position=%s WHERE dialog_id=%s AND row_key='state'",
        (len(history), group.id),
    )

    async def seed_watermark(member):
        reached = ReceiptWatermark.create_empty(
            dialog_id=group.id, user_id=member, watermark_id=uuid7(), now=now
        )
        advance = (
            reached.advance_read if member == reader else reached.advance_delivered
        )
        checkpoint = history[0] if member == reader else history[1]
        advance(actor_id=member, dialog=group, through=checkpoint, now=now)
        await runtime.session.execute(
            "INSERT INTO canonical_rows (dialog_id, row_key, revision, payload) "
            "VALUES (%s, %s, %s, %s)",
            (
                group.id,
                f"watermark:{member}",
                reached.version,
                reached.model_dump_json(),
            ),
        )

    for batch in batched((*members[:100], reader), 16, strict=False):
        await asyncio.gather(*(seed_watermark(member) for member in batch))

    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: author
    path = f"/api/v1/dialogues/{group.id}/messages"
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        readers = path + f"/{history[0].id}/readers"
        response = await client.get(readers, params={"limit": 1})
        assert response.status_code == 200, response.text
        empty = response.json()
        assert empty["items"] == []
        assert empty["nextCursor"]
        response = await client.get(
            readers, params={"limit": 1, "cursor": empty["nextCursor"]}
        )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "items": [{"readerId": str(reader), "statusVersion": 2}],
            "nextCursor": None,
        }

        calls = []
        execute = cassandra_session.execute_async

        def watch(query, parameters=None, **kwargs):
            batch_query = "SELECT payload FROM canonical_rows" in str(query)
            if batch_query and "row_key IN" in str(query):
                calls.append(len(parameters) - 1)
            return execute(query, parameters, **kwargs)

        with monkeypatch.context() as probe:
            probe.setattr(cassandra_session, "execute_async", watch)
            one = await client.get(
                path, params={"receiptView": "watermarks-v1", "limit": 1}
            )
            assert calls == [100] * 10
            calls.clear()
            page = await client.get(path, params={"receiptView": "watermarks-v1"})
            assert calls == [100] * 10
        assert one.status_code == page.status_code == 200
        assert [item["deliveryStatus"] for item in one.json()["items"]] == ["READ"]
        assert [item["deliveryStatus"] for item in page.json()["items"]] == [
            "READ",
            "DELIVERED",
            "SENT",
            "SENT",
        ]
