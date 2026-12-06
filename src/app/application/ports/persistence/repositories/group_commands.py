from typing import Protocol
from uuid import UUID

from app.application.dto.messages import EditGroupMessageTextResult, MessageTombstoneDTO
from app.application.ports.persistence.models import (
    DeleteMessageAcceptance,
    DeleteMessageIntent,
    DialogSnapshot,
    GroupCreationAcceptance,
    GroupCreationIntent,
    GroupEditAcceptance,
    GroupEditIntent,
    GroupMembershipAcceptance,
    GroupMembershipIntent,
    GroupMetadataAcceptance,
    GroupMetadataIntent,
    GroupMutation,
    GroupOwnershipAcceptance,
    GroupOwnershipIntent,
    GroupReceiptCommit,
    GroupSnapshot,
)
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.aggregates.message import Message
from app.domain.aggregates.receipt_watermark import ReceiptWatermark
from app.domain.value_objects.message_send_key import MessageSendKey


class GroupCreationRepositoryProtocol(Protocol):
    """Создание начального канонического состояния группы."""

    async def get_creation_result(
        self, command_id: UUID
    ) -> GroupCreationAcceptance | None:
        """Читает неизменяемый результат по глобальному ID операции создания."""
        ...

    async def create_or_get_group(
        self, group: GroupDialog, *, command_id: UUID, intent: GroupCreationIntent
    ) -> GroupCreationAcceptance:
        """
        Атомарно сохраняет группу с ревизией 1, параметры и результат создания.

        ID группы совпадает с ID операции. При конкуренции возвращает сохранённый
        результат. Неизвестный исход проверяет по записи операции или сообщает о
        недоступности.
        """
        ...

    async def get_by_id(self, dialog_id: UUID) -> GroupSnapshot | None:
        """Читает актуальный состав группы для восстановления проекций."""
        ...


class GroupRevisionRepositoryProtocol(Protocol):
    """
    Чтения на `at_revision` подтверждают наличие или отсутствие данных на одной ревизии
    группы.

    При неподтверждённой ревизии выдаёт `GroupReadConflictError`. При недоступности
    хранилища выдаёт `StorageUnavailableError`.
    """

    async def get_by_id(self, dialog_id: UUID) -> GroupSnapshot | None:
        """Читает изолированный снимок группы, ревизии и последней позиции сообщения."""
        ...


class GroupCommitRepositoryProtocol(GroupRevisionRepositoryProtocol, Protocol):
    async def try_commit(
        self, expected: GroupSnapshot, mutation: GroupMutation, *, command_id: UUID
    ) -> bool:
        """
        Атомарно сверяет ревизию группы, фиксирует результат команды и продвигает
        ревизию.

        `mutation=None` подтверждает актуальность прав. Отправка резервирует ключ и ID и
        занимает позицию `last_position + 1`. Правка сверяет версию сообщения и
        сохраняет атрибуты отправки. Подтверждение сохраняет ID, повышает версию на один
        и запрещает откат границ.

        При доказанном конфликте возвращает `False` без записи. Неизвестный исход
        проверяет по `command_id` или сообщает `StorageUnavailableError`. Граница записи
        описана в ADR-0001.
        """
        ...


class GroupMembershipRepositoryProtocol(GroupRevisionRepositoryProtocol, Protocol):
    async def get_membership_result(
        self, dialog_id: UUID, command_id: UUID, *, at_revision: int
    ) -> GroupMembershipAcceptance | None:
        """
        Читает результат команды состава или подтверждает его отсутствие на заданной
        ревизии.
        """
        ...

    async def try_commit_membership(
        self,
        expected: GroupSnapshot,
        candidate: GroupDialog,
        *,
        command_id: UUID,
        intent: GroupMembershipIntent,
    ) -> bool:
        """
        Атомарно сохраняет состав, ревизию, параметры и результат команды.

        Занятый `command_id` в том же диалоге даёт `False` без записи. Неизвестный исход
        проверяет по сохранённому результату или сообщает `StorageUnavailableError`.
        Данные сохраняются до завершения восстановления.
        """
        ...


class GroupReceiptRepositoryProtocol(GroupRevisionRepositoryProtocol, Protocol):
    async def try_commit(
        self,
        expected: GroupReceiptCommit,
        mutation: ReceiptWatermark | None,
        *,
        command_id: UUID,
    ) -> bool:
        """Атомарно сохраняет ACK с планом доставки всем авторам из диапазона.

        При повторе сверяет ревизию и завершает ожидающие эффекты короткого ACK.
        Для длинного диапазона допустимо продолжить сохранённый план в фоне.
        """
        ...

    async def get_message(
        self, dialog_id: UUID, message_id: UUID, *, at_revision: int
    ) -> Message | None:
        """Читает изолированное сообщение диалога на заданной ревизии."""
        ...

    async def get_receipt(
        self, dialog_id: UUID, user_id: UUID, *, at_revision: int
    ) -> ReceiptWatermark | None:
        """Читает изолированные границы доставки и прочтения на заданной ревизии."""
        ...


class GroupSendRepositoryProtocol(GroupRevisionRepositoryProtocol, Protocol):
    async def get_sent_message(
        self, dialog_id: UUID, send_key: MessageSendKey, *, at_revision: int
    ) -> Message | None: ...

    async def try_commit(
        self, expected: GroupSnapshot, mutation: Message | None, *, command_id: UUID
    ) -> bool: ...


class GroupMessageRepositoryProtocol(GroupCommitRepositoryProtocol, Protocol):
    async def get_message_by_id(
        self, dialog_id: UUID, message_id: UUID, *, at_revision: int
    ) -> Message | None:
        """Читает изолированное сообщение по ID в диалоге на заданной ревизии."""
        ...

    async def get_sent_message(
        self, dialog_id: UUID, send_key: MessageSendKey, *, at_revision: int
    ) -> Message | None:
        """
        Читает текущую редакцию сообщения по ключу на заданной ревизии.

        При повторе до правки сверяют нормализованное содержимое, после неё — диалог,
        автора и вложения в исходном порядке.
        """
        ...


class MessageChangeRepositoryProtocol[Snapshot: DialogSnapshot](Protocol):
    async def get_by_id(self, dialog_id: UUID) -> Snapshot | None: ...

    async def try_commit(
        self, expected: Snapshot, mutation: None, *, command_id: UUID
    ) -> bool: ...

    async def get_message_by_id(
        self, dialog_id: UUID, message_id: UUID, *, at_revision: int
    ) -> Message | None: ...


class MessageEditRepositoryProtocol[Snapshot: DialogSnapshot](
    MessageChangeRepositoryProtocol[Snapshot], Protocol
):
    async def get_edit_result(
        self, dialog_id: UUID, command_id: UUID, *, at_revision: int
    ) -> GroupEditAcceptance | None:
        """
        Читает неизменяемые параметры и результат правки на подтверждённой ревизии.
        """
        ...

    async def try_commit_edit(
        self,
        expected: Snapshot,
        candidate: Message | None,
        *,
        command_id: UUID,
        intent: GroupEditIntent,
        result: EditGroupMessageTextResult,
    ) -> bool:
        """
        Атомарно сохраняет ревизию и неизменяемый результат редактирования, в том числе
        при совпадении текста.

        Занятый ID даёт `False` без записи. Неизвестный исход проверяет по записи
        команды или сообщает `StorageUnavailableError`. При повторе `try_commit(None)`
        подтверждает актуальность прав, сохраняя результат и версию сообщения.
        """
        ...


class GroupEditRepositoryProtocol(
    GroupCommitRepositoryProtocol,
    MessageEditRepositoryProtocol[GroupSnapshot],
    Protocol,
):
    """Порт групповых команд с поддержкой редактирования сообщений."""


class MessageDeleteRepositoryProtocol[Snapshot: DialogSnapshot](
    MessageChangeRepositoryProtocol[Snapshot], Protocol
):
    async def get_delete_result(
        self, dialog_id: UUID, command_id: UUID, *, at_revision: int
    ) -> DeleteMessageAcceptance | None: ...

    async def try_commit_delete(
        self,
        expected: Snapshot,
        candidate: Message | None,
        *,
        command_id: UUID,
        intent: DeleteMessageIntent,
        result: MessageTombstoneDTO,
    ) -> bool: ...


class GroupMetadataRepositoryProtocol(GroupRevisionRepositoryProtocol, Protocol):
    async def get_metadata_result(
        self, dialog_id: UUID, command_id: UUID, *, at_revision: int
    ) -> GroupMetadataAcceptance | None:
        """
        Читает результат команды метаданных или подтверждает его отсутствие на заданной
        ревизии.
        """
        ...

    async def try_commit_metadata(
        self,
        expected: GroupSnapshot,
        candidate: GroupDialog,
        *,
        command_id: UUID,
        intent: GroupMetadataIntent,
    ) -> bool:
        """
        Проверяет ревизию и атомарно сохраняет новую версию группы и результат команды.
        """
        ...


class GroupOwnershipRepositoryProtocol(GroupRevisionRepositoryProtocol, Protocol):
    async def get_ownership_result(
        self, dialog_id: UUID, command_id: UUID, *, at_revision: int
    ) -> GroupOwnershipAcceptance | None:
        """
        Читает результат передачи владения или подтверждает его отсутствие на заданной
        ревизии.
        """
        ...

    async def try_commit_ownership(
        self,
        expected: GroupSnapshot,
        candidate: GroupDialog,
        *,
        command_id: UUID,
        intent: GroupOwnershipIntent,
    ) -> bool:
        """
        Проверяет ревизию и атомарно сохраняет нового владельца группы и результат
        команды.
        """
        ...


class GroupCommandRepositoryProtocol(
    GroupCreationRepositoryProtocol,
    GroupMembershipRepositoryProtocol,
    GroupOwnershipRepositoryProtocol,
    GroupMetadataRepositoryProtocol,
    GroupMessageRepositoryProtocol,
    GroupEditRepositoryProtocol,
    GroupReceiptRepositoryProtocol,
    Protocol,
):
    """
    Составной порт групповых команд. Каждый обработчик использует порт своего сценария.
    """
