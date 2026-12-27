from uuid import UUID

from pydantic import Field

from app.application.commands.base import BaseCommand
from app.application.dto.groups import GroupDialogDTO
from app.domain.value_objects.group_profile import ProfileChange


class RenameGroupDialogCommand(BaseCommand[GroupDialogDTO]):
    dialog_id: UUID
    actor_id: UUID
    command_id: UUID
    new_title: str | None = Field(default=None)
    profile_change: ProfileChange | None = Field(default=None)
