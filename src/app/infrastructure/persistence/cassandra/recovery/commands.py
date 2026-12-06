from collections.abc import Awaitable, Callable
from uuid import UUID

from pydantic import BaseModel

from app.application.exceptions.dependencies import StorageUnavailableError
from app.infrastructure.persistence.cassandra.driver.statements import conditional_write
from app.infrastructure.persistence.cassandra.limits import MAX_ATTEMPTS
from app.infrastructure.persistence.cassandra.recovery.work import (
    CassandraWork,
    WorkItem,
)
from app.infrastructure.persistence.cassandra.repositories.group_commands import (
    CassandraGroupCommands,
)


class CommandWork(BaseModel):
    dialog_id: UUID
    command_id: UUID
    revision: int

    @property
    def key(self) -> str:
        return f"{self.dialog_id}:{self.command_id}@{self.revision}"


async def repair_commands(
    work: CassandraWork,
    limit: int,
    finish: Callable[[CommandWork], Awaitable[bool | None]],
) -> int:
    """Восстанавливает команды одной очереди по сохранённым идентификаторам."""

    async def process(item: WorkItem) -> None:
        await finish(CommandWork.model_validate_json(item.payload))

    return await work.repair(limit, process)


async def recover_projected_result(
    journal: CassandraGroupCommands,
    dialog_id: UUID,
    command_id: UUID,
    matches: Callable[[str, str, str], bool],
    finish: Callable[[CommandWork], Awaitable[bool | None]],
) -> str | None:
    """Завершает незаконченные проекции и возвращает исходный архивный результат."""
    working = await journal.working_command(dialog_id, command_id)
    if working is not None:
        if not matches(working.command_kind, working.intent, working.result):
            return None
        await finish(
            CommandWork(
                dialog_id=dialog_id,
                command_id=command_id,
                revision=working.revision - 1,
            )
        )
    archived = await journal.archived_command(dialog_id, command_id)
    if archived is None:
        if working is not None:
            raise StorageUnavailableError("Command effects are pending")
        return None
    if matches(archived.command_kind, archived.intent, archived.result):
        return archived.result
    return None


async def complete_command_projection(
    journal: CassandraGroupCommands,
    work: CassandraWork,
    task: CommandWork,
    command_kinds: tuple[str, ...],
    project: Callable[[str], Awaitable[bool | None]],
) -> bool:
    dialog_id = task.dialog_id
    for _ in range(MAX_ATTEMPTS):
        head = await journal.revision(dialog_id)
        if head is None:
            raise StorageUnavailableError("Command dialog is missing")
        record = await journal.working_command(dialog_id, task.command_id)
        if record is None:
            if head.revision == task.revision:
                # Fence a writer that enqueued recovery before attempting its CAS.
                await work.session.execute(
                    conditional_write(
                        "UPDATE canonical_rows SET revision=%s WHERE dialog_id=%s "
                        "AND row_key='state' IF revision=%s",
                        partition=dialog_id,
                    ),
                    (head.revision + 1, dialog_id, head.revision),
                )
                continue
            break
        if record.command_kind not in command_kinds:
            break
        if await project(record.result) is False:
            return False
        if await journal.archive_command(
            dialog_id, head, "command:" + str(task.command_id), record
        ):
            break
    else:
        raise StorageUnavailableError("Command retirement is busy")
    await work.remove(task.key, task.model_dump_json())
    return True
