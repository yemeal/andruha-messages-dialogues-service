"""Index pre-V005 gaps for the specified users without stopping their writers."""

import argparse
import asyncio
from uuid import UUID

from cqltrack.config import Config

from app.infrastructure.persistence.cassandra.driver.connection import (
    cassandra_connection,
)
from app.infrastructure.persistence.cassandra.projections.journal import (
    UserProjectionJournal,
)


async def run(config: str, users: list[UUID]) -> int:
    complete = True
    async with cassandra_connection(Config.load(config)) as session:
        journal = UserProjectionJournal(session)
        for user_id in users:
            indexed = await journal.index_existing_cards(user_id)
            print(user_id, "indexed" if indexed else "revision changed; retry")
            complete &= indexed
    return 0 if complete else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("users", type=UUID, nargs="+")
    parser.add_argument("--config", default="cqltrack.yml")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run(args.config, args.users)))


if __name__ == "__main__":
    main()
