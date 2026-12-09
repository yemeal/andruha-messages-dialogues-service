from uuid import uuid7

import httpx2
import pytest

from app.application.services.outbox_publisher import OutboxPublisher
from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.cursors import CursorCodec


@pytest.mark.asyncio
async def test_group_lifecycle_is_durable_and_addresses_the_departing_member(
    cassandra_session,
):
    owner, member, dialog = uuid7(), uuid7(), uuid7()

    class RegisteredUsers:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, member}

    runtime = MessagingRuntime(
        cassandra_session,
        RegisteredUsers(),
        None,
        CursorCodec(b"l" * 32),
        group_lifecycle_events_enabled=True,
    )
    app = create_app(runtime=runtime)
    app.dependency_overrides[get_actor] = lambda: owner
    root = "/api/v1/dialogues"
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://messages"
    ) as client:
        created = await client.post(
            root + "/groups",
            headers={"Idempotency-Key": str(dialog)},
            json={"title": "Private group", "initialMemberIds": [str(member)]},
        )
        assert created.status_code == 200
        headers = {"Idempotency-Key": str(uuid7())}
        for _ in range(2):
            removed = await client.delete(
                f"{root}/{dialog}/members/{member}", headers=headers
            )
            assert removed.status_code == 204

    events = []

    async def publish(topic: str, key: str, envelope: dict) -> None:
        assert topic == "messaging.events.v1"
        assert envelope["eventType"] == "group.lifecycle.v1"
        assert key == envelope["payload"]["targetUserId"]
        events.append(envelope)

    relay = OutboxPublisher(runtime.messages.outbox, publish)
    await relay.publish_batch()
    assert await relay.publish_batch() == 0
    assert len({event["eventId"] for event in events}) == 4
    expected = {
        ("group.created", str(owner), 1),
        ("group.created", str(member), 1),
        ("group.members_changed", str(owner), 2),
        ("group.member_removed", str(member), 2),
    }
    assert len(events) == len(expected)
    assert {
        (body["changeType"], body["targetUserId"], body["groupVersion"])
        for event in events
        if (body := event["payload"])
    } == expected
    for event in events:
        assert set(event["payload"]) == {
            "dialogId",
            "targetUserId",
            "groupVersion",
            "changeType",
        }
        assert event["payload"]["dialogId"] == str(dialog)
