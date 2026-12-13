from app.application.commands.groups.limits import MAX_GROUP_COMMAND_ATTEMPTS
from app.application.dto.attachments import AttachmentSnapshotDTO
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import GroupReadConflictError
from app.application.ports.queries.shared_content import SharedReads
from app.application.queries.dialogues.get_dialog_kind.handler import (
    GetDialogKindHandler,
)
from app.application.queries.dialogues.get_dialog_kind.query import GetDialogKindQuery
from app.application.queries.dialogues.get_shared_content.query import (
    GetSharedContentQuery,
)
from app.application.queries.dialogues.get_shared_content.result import (
    SharedItem,
    SharedPage,
)
from app.domain.policies.shared_content import shared_parts


class GetSharedContentHandler:
    """Проверяет доступ на каждой странице, продолжает даже внутри альбома."""

    def __init__(self, access: GetDialogKindHandler, reads: SharedReads) -> None:
        self._access = access
        self._reads = reads

    async def __call__(self, query: GetSharedContentQuery) -> SharedPage:
        access = GetDialogKindQuery(actor_id=query.actor_id, dialog_id=query.dialog_id)
        for _ in range(MAX_GROUP_COMMAND_ATTEMPTS):
            _, revision = await self._access.resolve(access)
            try:
                window = await self._reads.window(
                    query.dialog_id,
                    query.kind,
                    start=query.start,
                    through=query.through,
                    at_revision=revision,
                    limit=query.limit,
                )
                break
            except GroupReadConflictError:
                continue
        else:
            raise StorageUnavailableError("Dialog revision kept changing")
        items: list[SharedItem] = []
        for message in window.messages:
            position = message.position.value
            for part in shared_parts(message):
                if part.kind != query.kind or (
                    position == query.start and part.ordinal < query.ordinal
                ):
                    continue
                if len(items) == query.limit:
                    return SharedPage(
                        items=tuple(items),
                        through=window.through,
                        resume_position=position,
                        resume_ordinal=part.ordinal,
                    )
                items.append(
                    SharedItem(
                        message_id=message.id,
                        sender_id=message.sender_id,
                        sent_at=message.created_at,
                        position=position,
                        version=message.version,
                        kind=part.kind,
                        ordinal=part.ordinal,
                        object_id=part.object_id,
                        url=part.url,
                        attachment=AttachmentSnapshotDTO.model_validate(
                            part.attachment, from_attributes=True
                        )
                        if part.attachment
                        else None,
                    )
                )
        return SharedPage(
            items=tuple(items),
            through=window.through,
            resume_position=window.resume_position,
        )
