import json
from base64 import b64encode
from unittest.mock import AsyncMock

import pytest
from aiokafka import AIOKafkaProducer

from app.infrastructure.messaging.kafka_commands import (
    KafkaCommandConsumer,
    KafkaCommandRecord,
)
from app.infrastructure.messaging.kafka_publisher import KafkaEventPublisher


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key", [pytest.param(b"\x00\xff", id="binary-key"), pytest.param(None, id="no-key")]
)
async def test_dead_letter_publishes_with_the_original_kafka_key(
    key: bytes | None,
) -> None:
    original = b"{}"
    producer = AsyncMock(spec=AIOKafkaProducer)
    publisher = KafkaEventPublisher(producer)
    commit = AsyncMock()
    consumer = KafkaCommandConsumer(AsyncMock(), publisher.publish, commit)

    await consumer.handle(
        KafkaCommandRecord("messaging.commands.v1", 2, 17, key, original)
    )

    sent = producer.send_and_wait.await_args
    assert sent is not None
    assert sent.args == ("messaging.commands.v1.dlq",)
    assert sent.kwargs["key"] == key
    envelope = json.loads(sent.kwargs["value"])
    assert envelope["originalValueBase64"] == b64encode(original).decode()
    assert envelope["source"]["keyBase64"] == (
        b64encode(key).decode() if key is not None else None
    )
    commit.assert_awaited_once_with("messaging.commands.v1", 2, 18)
