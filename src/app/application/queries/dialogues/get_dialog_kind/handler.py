from app.application.exceptions.groups import DialogNotFoundError
from app.application.ports.persistence.repositories.dialog_lookup import DialogKind
from app.application.ports.persistence.repositories.direct_dialogues import (
    DirectDialogRepositoryProtocol,
)
from app.application.ports.persistence.repositories.group_commands import (
    GroupRevisionRepositoryProtocol,
)
from app.application.ports.persistence.repositories.saved_dialogues import (
    SavedDialogRepositoryProtocol,
)
from app.application.queries.dialogues.get_dialog_kind.query import GetDialogKindQuery
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.aggregates.saved_dialog import SavedDialog


class GetDialogKindHandler:
    def __init__(
        self,
        direct: DirectDialogRepositoryProtocol,
        saved: SavedDialogRepositoryProtocol,
        groups: GroupRevisionRepositoryProtocol | None = None,
    ) -> None:
        self._direct = direct
        self._saved = saved
        self._groups = groups

    async def __call__(self, query: GetDialogKindQuery) -> DialogKind:
        kind, _ = await self.resolve(query)
        return kind

    async def resolve(self, query: GetDialogKindQuery) -> tuple[DialogKind, int | None]:
        kind, revision, _ = await self.resolve_dialog(query)
        return kind, revision

    async def resolve_dialog(
        self, query: GetDialogKindQuery
    ) -> tuple[DialogKind, int | None, DirectDialog | SavedDialog | GroupDialog]:
        direct = await self._direct.get_by_id(query.dialog_id)
        if direct is not None:
            direct.require_can_read(query.actor_id)
            return DialogKind.DIRECT, None, direct
        saved = await self._saved.get_by_id(query.dialog_id)
        if saved is None and self._groups is not None:
            group = await self._groups.get_by_id(query.dialog_id)
            if group is not None:
                group.dialog.require_can_read(query.actor_id)
                return DialogKind.GROUP, group.revision, group.dialog
        if saved is None:
            raise DialogNotFoundError(query.dialog_id)
        saved.require_can_read(query.actor_id)
        return DialogKind.SAVED, None, saved
