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
from app.domain.value_objects.group_profile import FileBanner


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
        profile = group.profile
        purpose = MediaPurpose.AVATAR
        object_id = group.avatar_object_id
        if query.source:
            source = (
                profile.avatar_source
                if query.kind == "avatar"
                else profile.banner_source
            )
            if (
                not source
                or query.actor_id != group.owner_id
                or source.owner_id != query.actor_id
            ):
                raise DialogNotFoundError(query.dialog_id)
            object_id = source.object_id
            if query.kind == "banner":
                purpose = MediaPurpose.BANNER_SOURCE
        elif query.kind == "banner":
            banner = profile.banner
            if not isinstance(banner, FileBanner) or query.object_id not in (
                banner.object_id,
                banner.poster_id,
            ):
                raise DialogNotFoundError(query.dialog_id)
            purpose = MediaPurpose.BANNER
            object_id = query.object_id
        if object_id is None:
            raise DialogNotFoundError(query.dialog_id)
        try:
            return await self._storage.create_download(object_id, purpose)
        except ObjectNotUsableError as error:
            raise DialogNotFoundError(query.dialog_id) from error
