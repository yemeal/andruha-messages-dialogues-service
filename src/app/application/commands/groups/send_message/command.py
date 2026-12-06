from uuid import UUID

from pydantic import Field

from app.application.commands.base import BaseCommand
from app.application.commands.groups.send_message.result import SendGroupMessageResult


class SendGroupMessageCommand(BaseCommand[SendGroupMessageResult]):
    """
    Отправка в группу с постоянным `client_message_id` для повторов.

    Каждая новая отправка получает новый ID. После правки повтор с тем же ключом,
    диалогом и вложениями возвращает текущую редакцию.
    """

    dialog_id: UUID
    actor_id: UUID
    client_message_id: UUID = Field(
        description="UUIDv7 одной отправки; новый для нового сообщения, прежний для retry."
    )
    text: str | None = Field(default=None)
    attachment_ids: tuple[UUID, ...] = Field(default=())
