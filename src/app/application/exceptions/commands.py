from app.application.exceptions.base import ApplicationError


class CommandIntentConflictError(ApplicationError):
    """Идентификатор уже принят с другим намерением команды."""
