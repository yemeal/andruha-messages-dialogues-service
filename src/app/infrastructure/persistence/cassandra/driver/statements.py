import re
from uuid import UUID

from cassandra import ConsistencyLevel, DriverException, RequestExecutionException
from cassandra.cluster import NoHostAvailable
from cassandra.query import SimpleStatement

DRIVER_ERRORS = (
    DriverException,
    RequestExecutionException,
    NoHostAvailable,
    OSError,
    TimeoutError,
)


def validate_keyspace(name: object) -> str:
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", name):
        raise ValueError(
            "Keyspace must be a lowercase CQL identifier of at most 48 characters"
        )
    return name


def quorum(query: str, *, partition: UUID | None = None) -> SimpleStatement:
    return SimpleStatement(
        query,
        consistency_level=ConsistencyLevel.QUORUM,
        routing_key=partition.bytes if partition else None,
    )


def serial_read(query: str, *, partition: UUID | None = None) -> SimpleStatement:
    return SimpleStatement(
        query,
        consistency_level=ConsistencyLevel.SERIAL,
        routing_key=partition.bytes if partition else None,
    )


def conditional_write(query: str, *, partition: UUID | None = None) -> SimpleStatement:
    return SimpleStatement(
        query,
        consistency_level=ConsistencyLevel.QUORUM,
        serial_consistency_level=ConsistencyLevel.SERIAL,
        routing_key=partition.bytes if partition else None,
    )
