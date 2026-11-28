from uuid import UUID

from app.application.commands.base import BaseCommand
from app.application.dto.messages import MessageTombstoneDTO


class DeleteMessageCommand(BaseCommand[MessageTombstoneDTO]):
    dialog_id: UUID
    actor_id: UUID
    message_id: UUID
    command_id: UUID
