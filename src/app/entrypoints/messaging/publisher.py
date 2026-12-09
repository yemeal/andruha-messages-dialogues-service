"""Отдельный процесс публикации событий Messages из Cassandra в Kafka."""

import asyncio
import logging
import signal
from contextlib import suppress
from types import FrameType
from uuid import UUID

import structlog
from aiokafka import AIOKafkaProducer
from cqltrack.config import Config

from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.services.outbox_publisher import OutboxPublisher
from app.core.logging import setup_logging
from app.core.messaging import MessagingSettings
from app.entrypoints.messaging.health import (
    clear_readiness,
    readiness_path,
    watch_readiness,
)
from app.infrastructure.messaging.kafka_connection import load_broker_options
from app.infrastructure.messaging.kafka_publisher import KafkaEventPublisher
from app.infrastructure.persistence.cassandra.driver.connection import (
    cassandra_connection,
)
from app.infrastructure.persistence.cassandra.recovery.outbox import CassandraOutbox

POLL_SECONDS = 1
STARTUP_TIMEOUT_SECONDS = 15
DRAIN_TIMEOUT_SECONDS = 10
KAFKA_REQUEST_TIMEOUT_MS = 3000
EVENTS_TOPIC = "messaging.events.v1"
logger = structlog.get_logger()


async def _poll(publisher: OutboxPublisher, stopping: asyncio.Event) -> None:
    while not stopping.is_set():
        try:
            if await publisher.publish_batch(stopping=stopping):
                continue
        except StorageUnavailableError:
            logger.warning("outbox_storage_unavailable")
        with suppress(TimeoutError):
            await asyncio.wait_for(stopping.wait(), timeout=POLL_SECONDS)


async def main() -> None:
    ready_file = readiness_path("publisher")
    clear_readiness(ready_file)
    broker_options = load_broker_options()
    setup_logging()
    logging.getLogger("aiokafka").setLevel(logging.INFO)
    config = Config.load(str(MessagingSettings().cassandra_config))
    loop = asyncio.get_running_loop()
    stopping = asyncio.Event()

    def stop(_signum: int, _frame: FrameType | None) -> None:
        loop.call_soon_threadsafe(stopping.set)

    previous_handlers = {
        sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        async with cassandra_connection(config) as session:
            producer = AIOKafkaProducer(
                **broker_options,
                acks="all",
                request_timeout_ms=KAFKA_REQUEST_TIMEOUT_MS,
            )
            try:
                async with asyncio.timeout(STARTUP_TIMEOUT_SECONDS):
                    await producer.start()
                broker = KafkaEventPublisher(producer)
                outbox = CassandraOutbox(session)
                publisher = OutboxPublisher(outbox, broker.publish)

                async def dependencies_ready() -> bool:
                    await outbox.get(UUID(int=0))
                    metadata = await producer.client.fetch_all_metadata()
                    return bool(metadata.available_partitions_for_topic(EVENTS_TOPIC))

                async with (
                    watch_readiness(ready_file, stopping, dependencies_ready),
                    asyncio.TaskGroup() as tasks,
                ):
                    worker = tasks.create_task(_poll(publisher, stopping))
                    await stopping.wait()
                    try:
                        await asyncio.wait_for(worker, timeout=DRAIN_TIMEOUT_SECONDS)
                    except TimeoutError:
                        logger.warning("outbox_publisher_drain_timeout")
            finally:
                try:
                    async with asyncio.timeout(DRAIN_TIMEOUT_SECONDS):
                        await producer.stop()
                except TimeoutError:
                    logger.warning("kafka_producer_stop_timeout")
    finally:
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    asyncio.run(main())
