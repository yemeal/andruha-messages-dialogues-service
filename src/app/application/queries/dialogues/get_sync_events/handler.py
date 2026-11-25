from app.application.dto.reading import SyncBatch
from app.application.ports.reading import UserReadsProtocol
from app.application.queries.dialogues.get_sync_events.query import GetSyncEventsQuery


class GetSyncEventsHandler:
    def __init__(self, users: UserReadsProtocol) -> None:
        self._users = users

    async def __call__(self, query: GetSyncEventsQuery) -> SyncBatch:
        return await self._users.sync(
            query.actor_id,
            after=query.after,
            through=query.through,
            limit=query.limit,
            include_groups=query.include_groups,
        )
