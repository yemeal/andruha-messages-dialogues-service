from dataclasses import dataclass

from app.application.commands.groups.limits import MAX_GROUP_COMMAND_ATTEMPTS
from app.application.dto.dialogues import DialogSummary
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.ports.identity.member_profiles import (
    MemberProfile,
    MemberProfilesProtocol,
)
from app.application.ports.queries.dialogues import DialogCardReadsProtocol
from app.application.queries.dialogues.get_dialog_by_id.query import GetDialogByIdQuery
from app.application.queries.dialogues.get_dialog_kind.handler import (
    GetDialogKindHandler,
)
from app.application.queries.dialogues.get_dialog_kind.query import GetDialogKindQuery


@dataclass(frozen=True)
class DialogDetails:
    dialog: DialogSummary
    profiles: tuple[MemberProfile, ...] = ()


class GetDialogByIdHandler:
    def __init__(
        self,
        get_dialog_kind: GetDialogKindHandler,
        users: DialogCardReadsProtocol,
        profiles: MemberProfilesProtocol | None = None,
    ) -> None:
        self._get_dialog_kind = get_dialog_kind
        self._users = users
        self._profiles = profiles

    async def __call__(self, query: GetDialogByIdQuery) -> DialogSummary:
        return (await self.detail(query)).dialog

    async def detail(
        self, query: GetDialogByIdQuery, *, viewer_credential: str | None = None
    ) -> DialogDetails:
        access = GetDialogKindQuery(actor_id=query.actor_id, dialog_id=query.dialog_id)
        for _ in range(MAX_GROUP_COMMAND_ATTEMPTS):
            _, revision = await self._get_dialog_kind.resolve(access)
            result = await self._users.get_dialog(query.actor_id, query.dialog_id)
            profiles = ()
            if (
                result is not None
                and result.group
                and self._profiles
                and viewer_credential
            ):
                profiles = await self._profiles.read(
                    result.group.members, viewer_credential
                )
            if revision is not None:
                _, current = await self._get_dialog_kind.resolve(access)
                if revision != current:
                    continue
            if result is None:
                raise StorageUnavailableError("Dialog projection is incomplete")
            return DialogDetails(dialog=result, profiles=profiles)
        raise StorageUnavailableError("Dialog details revision kept changing")
