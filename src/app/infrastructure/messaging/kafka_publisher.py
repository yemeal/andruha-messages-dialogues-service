import json
from typing import Any

from aiokafka import AIOKafkaProducer
from aiokafka.errors import KafkaError, MessageSizeTooLargeError

from app.application.services.outbox_publisher import (
    InvalidPublishRecordError,
    PublishUnavailableError,
)


class KafkaEventPublisher:
    """Передаёт исходный конверт с сохранённым ключом и дожидается ACK Kafka."""

    def __init__(self, producer: AIOKafkaProducer) -> None:
        self._producer = producer

    async def publish(
        self, topic: str, key: str | bytes | None, payload: dict[str, Any]
    ) -> None:
        try:
            value = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
        except (TypeError, ValueError) as error:
            raise InvalidPublishRecordError() from error
        try:
            await self._producer.send_and_wait(
                topic, value=value, key=key.encode() if isinstance(key, str) else key
            )
        except MessageSizeTooLargeError as error:
            raise InvalidPublishRecordError() from error
        except (KafkaError, OSError) as error:
            raise PublishUnavailableError() from error
