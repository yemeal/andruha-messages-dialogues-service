"""Возвращает событие из карантина outbox в очередь публикации."""

import argparse
import asyncio
from uuid import UUID

from cqltrack.config import Config

from app.core.messaging import MessagingSettings
from app.infrastructure.persistence.cassandra.driver.connection import (
    cassandra_connection,
)
from app.infrastructure.persistence.cassandra.recovery.outbox import CassandraOutbox


async def redrive(event_id: UUID) -> bool:
    """Записывает запрос на повторную публикацию события."""
    config = Config.load(str(MessagingSettings().cassandra_config))
    async with cassandra_connection(config) as session:
        return await CassandraOutbox(session).request_redrive(event_id)


def main() -> None:
    """Запускает redrive одного события по eventId."""
    parser = argparse.ArgumentParser(
        description="Queue a quarantined outbox event for publishing"
    )
    parser.add_argument("event_id", type=UUID)
    args = parser.parse_args()
    if not asyncio.run(redrive(args.event_id)):
        raise SystemExit("Event is not in outbox quarantine")
    print(f"Queued outbox redrive for {args.event_id}")


if __name__ == "__main__":
    main()
