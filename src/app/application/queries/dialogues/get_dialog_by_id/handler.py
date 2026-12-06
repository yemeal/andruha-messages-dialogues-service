from dataclasses import dataclass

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
        await self._get_dialog_kind.resolve(access)
        result = await self._read_card(access)
        if result.group is None or self._profiles is None or not viewer_credential:
            return DialogDetails(dialog=result)

        profiles = await self._profiles.read(result.group.members, viewer_credential)
        # Новое сообщение обновляет карточку, а профиль по-прежнему относится к участнику.
        await self._get_dialog_kind.resolve(access)
        current = await self._read_card(access)
        members = frozenset(current.group.members) if current.group is not None else ()
        return DialogDetails(
            dialog=current,
            profiles=tuple(
                profile for profile in profiles if profile.user_id in members
            ),
        )

    async def _read_card(self, access: GetDialogKindQuery) -> DialogSummary:
        result = await self._users.get_dialog(access.actor_id, access.dialog_id)
        if result is None:
            await self._get_dialog_kind.resolve(access)
            raise StorageUnavailableError("Dialog projection is incomplete")
        return result
