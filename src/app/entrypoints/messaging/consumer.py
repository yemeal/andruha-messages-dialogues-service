"""Отдельный процесс чтения команд Messages с ручным commit Kafka."""

import asyncio
import logging
import os
import signal
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from types import FrameType
from typing import Any

import structlog
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition
from aiokafka.abc import ConsumerRebalanceListener
from aiokafka.errors import KafkaError
from cqltrack.config import Config

from app.application.exceptions.dependencies import (
    ProjectionUnavailableError,
    StorageUnavailableError,
)
from app.application.exceptions.groups import (
    ConcurrentModificationError,
    GroupReadConflictError,
)
from app.application.ports.objects.attachments import (
    AttachmentsUnavailableError,
    AttachmentVerifierProtocol,
)
from app.application.services.outbox_publisher import (
    OutboxPublisher,
    PublishUnavailableError,
)
from app.core.logging import setup_logging
from app.core.messaging import MessagingSettings
from app.entrypoints.messaging.health import (
    clear_readiness,
    readiness_path,
    watch_readiness,
)
from app.infrastructure.messaging.command_execution import CassandraCommandExecution
from app.infrastructure.messaging.kafka_commands import (
    COMMAND_TOPIC,
    KafkaCommandConsumer,
    KafkaCommandRecord,
)
from app.infrastructure.messaging.kafka_connection import load_broker_options
from app.infrastructure.messaging.kafka_publisher import KafkaEventPublisher
from app.infrastructure.object_storage import object_storage_connection
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.driver.connection import (
    cassandra_connection,
)
from app.infrastructure.persistence.cassandra.recovery.outbox import CassandraOutbox

DEFAULT_GROUP = "andruha-messages-commands-v1"
STARTUP_SECONDS = 15
DRAIN_SECONDS = 10
RECORD_SECONDS = 8
MAX_ATTEMPTS = 3
POLL_MILLISECONDS = 500
KAFKA_REQUEST_TIMEOUT_MS = 3000
DLQ_MAX_REQUEST_BYTES = 2 * 1024 * 1024
RETRYABLE_ERRORS = (
    StorageUnavailableError,
    ProjectionUnavailableError,
    ConcurrentModificationError,
    GroupReadConflictError,
    AttachmentsUnavailableError,
    PublishUnavailableError,
    KafkaError,
    TimeoutError,
    OSError,
)

logger = structlog.get_logger()


class _AssignmentChanged(Exception):
    pass


class _RetryBudgetExhausted(Exception):
    pass


class _AssignmentEpoch(ConsumerRebalanceListener):
    def __init__(self) -> None:
        self.value = 0
        self.in_flight: asyncio.Event | None = None

    async def on_partitions_revoked(self, revoked: set[TopicPartition]) -> None:
        self.value += 1
        if self.in_flight is not None:
            with suppress(TimeoutError):
                await asyncio.wait_for(self.in_flight.wait(), timeout=DRAIN_SECONDS)

    async def on_partitions_assigned(self, assigned: set[TopicPartition]) -> None:
        self.value += 1


async def _process(
    client: AIOKafkaConsumer,
    assignment: _AssignmentEpoch,
    record: KafkaCommandRecord,
    execute: CassandraCommandExecution,
    publisher: KafkaEventPublisher,
    stopping: asyncio.Event,
) -> None:
    epoch = assignment.value
    partition = TopicPartition(record.topic, record.partition)

    def owns_partition() -> bool:
        return assignment.value == epoch and partition in client.assignment()

    async def commit(topic: str, number: int, offset: int) -> None:
        if not owns_partition():
            raise _AssignmentChanged()
        await client.commit({TopicPartition(topic, number): offset})

    handler = KafkaCommandConsumer(execute, publisher.publish, commit)
    for attempt in range(MAX_ATTEMPTS):
        if stopping.is_set() or not owns_partition():
            return
        try:
            async with asyncio.timeout(RECORD_SECONDS):
                await handler.handle(record)
            return
        except _AssignmentChanged:
            return
        except RETRYABLE_ERRORS as error:
            if stopping.is_set() or not owns_partition():
                return
            logger.warning(
                "kafka_command_retry",
                partition=record.partition,
                offset=record.offset,
                attempt=attempt + 1,
                error_class=type(error).__name__,
            )
            if attempt + 1 == MAX_ATTEMPTS:
                raise _RetryBudgetExhausted("Command offset is pending") from None
            with suppress(TimeoutError):
                await asyncio.wait_for(stopping.wait(), timeout=0.5 * 2**attempt)


async def consume_commands(
    session: AsyncCassandraSession,
    broker_options: dict[str, Any],
    *,
    group_id: str,
    stopping: asyncio.Event,
    receipt_writes_enabled: bool = True,
    send_rejection_sync_enabled: bool = True,
    command_result_publish_enabled: bool = False,
    ready_file: Path | None = None,
    attachments: AttachmentVerifierProtocol | None = None,
) -> None:
    assignment = _AssignmentEpoch()
    client = AIOKafkaConsumer(
        **broker_options,
        group_id=group_id,
        enable_auto_commit=False,
        auto_offset_reset="earliest",
        max_poll_interval_ms=60_000,
        session_timeout_ms=15_000,
        request_timeout_ms=KAFKA_REQUEST_TIMEOUT_MS,
    )
    client.subscribe([COMMAND_TOPIC], listener=assignment)
    producer = AIOKafkaProducer(
        **broker_options,
        acks="all",
        request_timeout_ms=KAFKA_REQUEST_TIMEOUT_MS,
        max_request_size=DLQ_MAX_REQUEST_BYTES,
    )
    publisher = KafkaEventPublisher(producer)
    result_publisher = (
        OutboxPublisher(CassandraOutbox(session), publisher.publish)
        if command_result_publish_enabled
        else None
    )
    execution = CassandraCommandExecution(
        session,
        receipt_writes_enabled=receipt_writes_enabled,
        send_rejection_sync_enabled=send_rejection_sync_enabled,
        publish_result=result_publisher.publish_message if result_publisher else None,
        attachments=attachments,
    )

    async def dependencies_ready() -> bool:
        await execution.validate_schema()
        topics = await client.topics()
        return {COMMAND_TOPIC, f"{COMMAND_TOPIC}.dlq"} <= topics

    try:
        await execution.validate_schema()
        async with asyncio.timeout(STARTUP_SECONDS):
            await producer.start()
            await client.start()
        async with watch_readiness(ready_file, stopping, dependencies_ready):
            while not stopping.is_set():
                batch = await client.getmany(
                    timeout_ms=POLL_MILLISECONDS, max_records=1
                )
                for records in batch.values():
                    for message in records:
                        record = KafkaCommandRecord(
                            message.topic,
                            message.partition,
                            message.offset,
                            message.key,
                            message.value,
                        )
                        completed = asyncio.Event()
                        assignment.in_flight = completed
                        try:
                            await _process(
                                client,
                                assignment,
                                record,
                                execution,
                                publisher,
                                stopping,
                            )
                        finally:
                            completed.set()
                            assignment.in_flight = None
    finally:
        try:
            await _stop_client(client.stop)
        finally:
            await _stop_client(producer.stop)


async def _stop_client(stop: Callable[[], Awaitable[None]]) -> None:
    try:
        async with asyncio.timeout(DRAIN_SECONDS):
            await stop()
    except TimeoutError:
        logger.warning("kafka_command_client_stop_timeout")


async def main() -> None:
    ready_file = readiness_path("consumer")
    clear_readiness(ready_file)
    setup_logging()
    logging.getLogger("aiokafka").setLevel(logging.INFO)
    broker_options = load_broker_options()
    group = os.environ.get("KAFKA_COMMAND_GROUP_ID", DEFAULT_GROUP).strip()
    if not group:
        raise ValueError("KAFKA_COMMAND_GROUP_ID must not be empty")
    settings = MessagingSettings()
    config = Config.load(str(settings.cassandra_config))
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()

    def stop(_signum: int, _frame: FrameType | None) -> None:
        loop.call_soon_threadsafe(stopping.set)

    previous = {
        sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        async with (
            cassandra_connection(config) as session,
            object_storage_connection(settings) as attachments,
        ):
            await consume_commands(
                session,
                broker_options,
                group_id=group,
                stopping=stopping,
                receipt_writes_enabled=settings.receipt_writes_enabled,
                send_rejection_sync_enabled=settings.send_rejection_sync_enabled,
                command_result_publish_enabled=settings.command_result_publish_enabled,
                ready_file=ready_file,
                attachments=attachments,
            )
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    asyncio.run(main())
