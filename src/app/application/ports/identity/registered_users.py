from typing import Protocol
from uuid import UUID


class RegisteredUsersProtocol(Protocol):
    async def require_registered_many(self, user_ids: tuple[UUID, ...]) -> None:
        """
        Проверяет завершённую регистрацию пользователей в Identity пакетами
        ограниченного размера.
        """
        ...

    async def require_registered(self, user_id: UUID) -> None:
        """
        Проверяет завершённую регистрацию пользователя в Identity.

        Подтверждённый отказ даёт `UserNotRegisteredError`. Если Identity не дал
        достоверного ответа, возникает `IdentityUnavailableError`.
        """
        ...
