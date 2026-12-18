from app.application.exceptions.groups import DialogNotFoundError
from app.application.ports.objects.attachments import (
    MediaDownload,
    MediaDownloadProtocol,
    MediaPurpose,
    ObjectNotUsableError,
)
from app.application.queries.groups.get_avatar_download.query import (
    GetAvatarDownloadQuery,
)
from app.application.queries.groups.get_group_by_id.handler import GetGroupByIdHandler
from app.application.queries.groups.get_group_by_id.query import GetGroupByIdQuery


class GetAvatarDownloadHandler:
    def __init__(
        self, groups: GetGroupByIdHandler, storage: MediaDownloadProtocol
    ) -> None:
        self._groups = groups
        self._storage = storage

    async def __call__(self, query: GetAvatarDownloadQuery) -> MediaDownload:
        group = await self._groups(
            GetGroupByIdQuery(actor_id=query.actor_id, dialog_id=query.dialog_id)
        )
        if group.avatar_object_id is None:
            raise DialogNotFoundError(query.dialog_id)
        try:
            return await self._storage.create_download(
                group.avatar_object_id, MediaPurpose.AVATAR
            )
        except ObjectNotUsableError as error:
            raise DialogNotFoundError(query.dialog_id) from error
