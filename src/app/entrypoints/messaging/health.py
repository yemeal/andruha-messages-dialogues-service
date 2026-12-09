"""Readiness отдельных Kafka-ролей для проб процесса оркестратора."""

import argparse
import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import NamedTemporaryFile, gettempdir
from time import monotonic

from aiokafka.errors import KafkaError

from app.application.exceptions.dependencies import StorageUnavailableError
from app.infrastructure.persistence.cassandra.driver.statements import DRIVER_ERRORS

CHECK_INTERVAL = 3
CHECK_TIMEOUT = 2
READY_TTL = 7


def readiness_path(role: str) -> Path:
    configured = os.environ.get("MESSAGING_WORKER_HEALTH_FILE")
    if configured:
        return Path(configured)
    return Path(gettempdir()) / f"andruha-messages-{role}.ready"


def clear_readiness(path: Path) -> None:
    with suppress(OSError):
        path.unlink(missing_ok=True)


def _record_ready(path: Path) -> None:
    with NamedTemporaryFile(
        dir=path.parent, mode="w", encoding="ascii", delete=False
    ) as file:
        file.write(str(monotonic() + READY_TTL))
        temporary = Path(file.name)
    try:
        temporary.replace(path)
    finally:
        clear_readiness(temporary)


async def _watch(
    path: Path,
    stopping: asyncio.Event,
    check: Callable[[], Awaitable[bool]],
) -> None:
    while not stopping.is_set():
        ready = False
        with suppress(KafkaError, StorageUnavailableError, *DRIVER_ERRORS):
            async with asyncio.timeout(CHECK_TIMEOUT):
                ready = await check()
        if ready and not stopping.is_set():
            with suppress(OSError):
                _record_ready(path)
        else:
            clear_readiness(path)
        with suppress(TimeoutError):
            await asyncio.wait_for(stopping.wait(), timeout=CHECK_INTERVAL)
    clear_readiness(path)


@asynccontextmanager
async def watch_readiness(
    path: Path | None,
    stopping: asyncio.Event,
    check: Callable[[], Awaitable[bool]],
) -> AsyncIterator[None]:
    if path is None:
        yield
        return
    watcher = asyncio.create_task(_watch(path, stopping, check))
    try:
        yield
    finally:
        try:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher
        finally:
            clear_readiness(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("consumer", "publisher"))
    args = parser.parse_args(argv)
    try:
        expires_at = float(readiness_path(args.role).read_text(encoding="ascii"))
        return 0 if 0 < expires_at - monotonic() <= READY_TTL else 1
    except OSError, ValueError:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
