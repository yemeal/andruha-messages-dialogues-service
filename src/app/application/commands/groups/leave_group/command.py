from uuid import UUID

from app.application.commands.base import BaseCommand


class LeaveGroupCommand(BaseCommand[None]):
    dialog_id: UUID
    actor_id: UUID
    command_id: UUID
