from collections.abc import Callable
from datetime import datetime

from app.application.commands.groups.limits import MAX_GROUP_COMMAND_ATTEMPTS
from app.application.commands.groups.rename.command import RenameGroupDialogCommand
from app.application.dto.groups import GroupDialogDTO
from app.application.exceptions.groups import (
    ConcurrentModificationError,
    DialogNotFoundError,
    GroupMetadataConflictError,
    GroupReadConflictError,
    InvalidGroupCasRetryAttemptsError,
)
from app.application.ports.objects.attachments import (
    AttachmentsUnavailableError,
    AttachmentVerifierProtocol,
    BannerVerifierProtocol,
)
from app.application.ports.persistence.models import (
    GroupMetadataIntent,
    MetadataAction,
)
from app.application.ports.persistence.repositories.group_commands import (
    GroupMetadataRepositoryProtocol,
)
from app.domain.value_objects.group_profile import FileBanner, ProfileChange
from app.domain.value_objects.group_title import GroupTitle
from app.domain.value_objects.object_id import ObjectId


class RenameGroupDialogHandler:
    def __init__(
        self,
        groups: GroupMetadataRepositoryProtocol,
        clock: Callable[[], datetime],
        *,
        avatars: AttachmentVerifierProtocol | None = None,
        banners: BannerVerifierProtocol | None = None,
        max_attempts: int = MAX_GROUP_COMMAND_ATTEMPTS,
    ) -> None:
        if max_attempts < 1:
            raise InvalidGroupCasRetryAttemptsError(max_attempts)
        self._groups = groups
        self._clock = clock
        self._max_attempts = max_attempts
        self._avatars = avatars
        self._banners = banners

    async def _verified(
        self, command: RenameGroupDialogCommand, patch: ProfileChange
    ) -> ProfileChange:
        if patch.avatar_object_id:
            if self._avatars is None:
                raise AttachmentsUnavailableError()
            ids = (patch.avatar_object_id, patch.avatar_source_id)
            await self._avatars.require_ready(
                command.actor_id,
                tuple(ObjectId.from_uuid(item) for item in dict.fromkeys(ids) if item),
            )
        if isinstance(patch.banner, FileBanner) and patch.banner_source_id:
            if self._banners is None:
                raise AttachmentsUnavailableError()
            crop = await self._banners.verify_banner(
                command.actor_id, patch.banner_source_id, patch.banner
            )
            return ProfileChange.model_validate(
                {**patch.model_dump(exclude_unset=True), "banner_crop": crop}
            )
        return patch

    async def __call__(self, command: RenameGroupDialogCommand) -> GroupDialogDTO:
        # Валидация заголовка до сетевых/дисковых обращений
        title = (
            GroupTitle.from_str(command.new_title)
            if command.new_title is not None
            else None
        )
        patch = command.profile_change

        intent = GroupMetadataIntent(
            dialog_id=command.dialog_id,
            actor_id=command.actor_id,
            action=MetadataAction.PROFILE
            if patch is not None
            else MetadataAction.RENAME,
            title=title,
            profile_change=patch.model_dump_json(exclude_unset=True)
            if patch is not None
            else None,
        )
        verified: ProfileChange | None = None
        for _ in range(self._max_attempts):
            snapshot = await self._groups.get_by_id(command.dialog_id)
            if snapshot is None:
                raise DialogNotFoundError(command.dialog_id)
            snapshot.dialog.require_can_read(command.actor_id)

            try:
                accepted = await self._groups.get_metadata_result(
                    command.dialog_id, command.command_id, at_revision=snapshot.revision
                )
            except GroupReadConflictError:
                continue

            if accepted is not None:
                if accepted.intent != intent:
                    raise GroupMetadataConflictError()
                return accepted.result

            group = snapshot.dialog.model_copy(deep=True)
            if patch is not None:
                group.require_owner(command.actor_id)
                if verified is None:
                    verified = await self._verified(command, patch)
                group.edit_profile(
                    verified, title, now=self._clock(), actor_id=command.actor_id
                )
            elif title is not None:
                group.rename(title, now=self._clock(), actor_id=command.actor_id)

            if await self._groups.try_commit_metadata(
                snapshot, group, command_id=command.command_id, intent=intent
            ):
                return GroupDialogDTO.from_domain(group)

        raise ConcurrentModificationError("Group metadata revision kept changing")
