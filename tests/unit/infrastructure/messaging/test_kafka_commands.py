import asyncio
from base64 import b64encode
from contextlib import suppress
from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
async def test_poison_record_commits_only_after_dlq_broker_ack() -> None:
    from app.infrastructure.messaging.kafka_commands import (
        KafkaCommandConsumer,
        KafkaCommandRecord,
    )

    raw = b"\xffinvalid json"
    key = b"original key"
    record = KafkaCommandRecord("messaging.commands.v1", 2, 17, key, raw)
    sent = asyncio.Event()
    ack = asyncio.Event()
    apply = AsyncMock()
    commit = AsyncMock()

    async def publish(topic: str, _key: str, envelope: dict[str, object]) -> None:
        assert topic == "messaging.commands.v1.dlq"
        assert envelope["source"] == {
            "topic": "messaging.commands.v1",
            "partition": 2,
            "offset": 17,
            "keyBase64": b64encode(key).decode(),
        }
        assert envelope["failure"] == {
            "code": "kafka.record.invalid_json",
            "stage": "DECODE",
            "retryable": False,
        }
        assert envelope["originalValueBase64"] == b64encode(raw).decode()
        sent.set()
        await ack.wait()

    consumer = KafkaCommandConsumer(apply, publish, commit)
    processing = asyncio.create_task(consumer.handle(record))
    try:
        await asyncio.wait_for(sent.wait(), timeout=2)
        commit.assert_not_awaited()
        ack.set()
        await asyncio.wait_for(processing, timeout=2)
    finally:
        if not processing.done():
            processing.cancel()
            with suppress(asyncio.CancelledError):
                await processing

    apply.assert_not_awaited()
    commit.assert_awaited_once_with("messaging.commands.v1", 2, 18)
