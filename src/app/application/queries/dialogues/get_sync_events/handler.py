from app.application.commands.groups.limits import MAX_GROUP_COMMAND_ATTEMPTS
from app.application.dto.sync import SyncBatch
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import GroupReadConflictError
from app.application.ports.projections.dialogues import GroupDepartureEvent
from app.application.ports.queries.sync import UserSyncReadsProtocol
from app.application.queries.dialogues.get_sync_events.query import GetSyncEventsQuery


class GetSyncEventsHandler:
    def __init__(self, users: UserSyncReadsProtocol) -> None:
        self._users = users

    async def __call__(self, query: GetSyncEventsQuery) -> SyncBatch:
        batch = await self._users.sync_entries(
            query.actor_id,
            after=query.after,
            through=query.through,
            limit=query.limit,
        )
        entries = tuple(
            item
            for item in batch.items
            if (query.include_receipts or item.receipt is None)
            and (query.include_groups or item.send_rejection is None)
        )
        group_entries = tuple(
            item
            for item in entries
            if item.group_scoped or item.type.startswith("group.")
        )
        for _ in range(MAX_GROUP_COMMAND_ATTEMPTS):
            groups = (
                await self._users.group_snapshots(
                    [item.dialog_id for item in group_entries]
                )
                if query.include_groups and group_entries
                else {}
            )
            membership = {
                dialog_id: snapshot.revision
                for dialog_id, snapshot in groups.items()
                if snapshot is not None and query.actor_id in snapshot.dialog
            }
            visible = tuple(
                item
                for item in entries
                if (not item.group_scoped and not item.type.startswith("group."))
                or (
                    query.include_groups
                    and (item.dialog_id in membership)
                    != (item.type in GroupDepartureEvent)
                )
            )
            try:
                current = await self._users.refresh_sync_messages(visible, membership)
            except GroupReadConflictError:
                continue
            return batch.model_copy(update={"items": current})
        raise StorageUnavailableError("Sync group revision kept changing")
