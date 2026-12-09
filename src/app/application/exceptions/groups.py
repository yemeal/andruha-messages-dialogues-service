from uuid import UUID

from app.application.exceptions.base import ApplicationError


class DialogNotFoundError(ApplicationError):
    def __init__(self, dialog_id: UUID) -> None:
        self.dialog_id = dialog_id
        super().__init__(f"Dialog {dialog_id} was not found")


class ConcurrentModificationError(ApplicationError):
    """Исчерпан предел повторов после подтверждённых конфликтов ревизии."""


class GroupReadConflictError(ApplicationError):
    """Хранилище не подтвердило ожидаемую ревизию группы. Нужна новая попытка."""


class GroupCreationConflictError(ApplicationError):
    """Операция создания с этим идентификатором уже принята с другими параметрами."""


class GroupMembershipConflictError(ApplicationError):
    """
    Команда изменения состава с этим `command_id` уже принята с другими параметрами.
    """


class GroupMetadataConflictError(ApplicationError):
    """
    Команда изменения метаданных с этим `command_id` уже принята с другими параметрами.
    """


class GroupOwnershipConflictError(ApplicationError):
    """
    Команда передачи владения с этим `command_id` уже принята с другими параметрами.
    """


class CannotTransferOwnershipToSelfError(ApplicationError):
    """Попытка передать владение группой самому себе."""


class MessageNotFoundError(ApplicationError):
    def __init__(self, message_id: UUID) -> None:
        self.message_id = message_id
        super().__init__(f"Persisted message {message_id} was not found in dialog")


class MessageSendConflictError(ApplicationError):
    """Ключ отправки уже занят сообщением с несовместимым содержимым или атрибутами."""


class MessageEditConflictError(ApplicationError):
    """
    Команда редактирования с этим идентификатором уже принята с другими параметрами.
    """


class MessageVersionConflictError(ApplicationError):
    """Сохранённая версия сообщения отличается от ожидаемой для редактирования."""


class InvalidGroupCasRetryAttemptsError(ApplicationError):
    """Для условной записи групповой команды требуется хотя бы одна попытка."""

    def __init__(self, max_attempts: int) -> None:
        self.max_attempts = max_attempts
        super().__init__(
            f"Group command CAS retry attempts limit (max_attempts) must be positive, got {max_attempts}"
        )


InvalidGroupCommandMaxAttemptsError = InvalidGroupCasRetryAttemptsError
