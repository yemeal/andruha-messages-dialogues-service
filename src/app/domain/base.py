from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime
from typing import Annotated, Any, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.domain.clock import ensure_utc
from app.domain.exceptions.base import InvalidDomainTimestampError


class DomainModel(BaseModel):
    """
    Проверенное состояние предметной области с запретом прямого изменения полей.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        from_attributes=True,
        validate_assignment=True,
        validate_default=True,
        revalidate_instances="always",
        arbitrary_types_allowed=False,
        populate_by_name=True,
        ser_json_bytes="base64",
        ser_json_timedelta="iso8601",
    )

    def model_copy(
        self, *, update: Mapping[str, Any] | None = None, deep: bool = False
    ) -> Self:
        """Копия проходит ту же валидацию, что создание и восстановление."""
        values = self.model_dump(round_trip=True)
        if update is not None:
            values.update(update)
        return type(self).model_validate(deepcopy(values) if deep else values)

    @classmethod
    def model_construct(
        cls, _fields_set: set[str] | None = None, **values: Any
    ) -> Self:
        """Создаёт доменную модель с обязательной валидацией полей."""
        return cls.model_validate(values)


class Entity(DomainModel):
    """
    Идентичность и время создания, явно заданные вызывающей стороной.
    """

    id: Annotated[
        UUID,
        Field(
            description="Уникальный идентификатор сущности (UUIDv7)",
        ),
    ]
    created_at: Annotated[
        datetime,
        Field(
            description="Дата и время создания сущности (UTC)",
        ),
    ]

    @field_validator("created_at")
    @classmethod
    def _normalize_created_at(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class MutableEntity(Entity):
    """
    Изменяемая сущность с временем обновления в UTC.

    `_apply_changes` проверяет кандидатное состояние и обновляет время только при
    реальном изменении.
    """

    __hash__ = None

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        super().__pydantic_init_subclass__(**kwargs)
        # Pydantic генерирует hash заново для frozen-подклассов.
        # Изменяемые агрегаты сохраняют frozen-защиту полей, но не являются ключами.
        cls.__hash__ = None

    updated_at: Annotated[
        datetime | None,
        Field(
            default=None,
            description="Дата и время последнего обновления сущности (UTC)",
        ),
    ]

    @field_validator("updated_at")
    @classmethod
    def _normalize_updated_at(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return ensure_utc(value)

    @model_validator(mode="after")
    def _validate_timestamps(self) -> Self:
        if self.updated_at is not None and self.updated_at < self.created_at:
            raise InvalidDomainTimestampError()
        return self

    def _mark_updated(self, now: datetime) -> None:
        """
        Фиксирует время обновления в UTC. Отклоняет время раньше создания или
        предыдущего обновления.
        """
        candidate = self.__class__.model_validate(
            {
                **self.model_dump(),
                "updated_at": now,
            }
        )
        if (
            self.updated_at is not None
            and candidate.updated_at is not None
            and candidate.updated_at < self.updated_at
        ):
            raise InvalidDomainTimestampError()
        self._replace_state(candidate)

    def _replace_state(self, candidate: Self) -> None:
        """Заменяет состояние данными уже проверенного кандидата."""
        object.__setattr__(self, "__dict__", candidate.__dict__.copy())
        object.__setattr__(
            self, "__pydantic_fields_set__", candidate.model_fields_set.copy()
        )

    def _apply_changes(self, *, now: datetime, **changes: Any) -> bool:
        """
        Проверяет кандидата и применяет изменения атомарно.

        Возвращает `True` при изменении и `False` при совпадении с текущим состоянием.
        """
        # Сначала валидируем и нормализуем бизнес-поля на отдельном объекте.
        candidate = self.__class__.model_validate(
            {
                **self.model_dump(),
                **changes,
            }
        )

        if candidate == self:
            return False  # No-op: если ничего не изменилось, время не двигаем

        # Даже ошибка времени не должна оставлять частичное изменение.
        candidate._mark_updated(now)
        self._replace_state(candidate)
        return True


class VersionedMutableEntity(MutableEntity):
    """
    Изменяемая сущность с версией для оптимистического контроля записи.

    При изменении состояния `_apply_changes` обновляет `updated_at` и повышает версию на
    один.
    """

    version: Annotated[
        int,
        Field(
            default=1,
            ge=1,
            strict=True,
            description="Номер версии сущности (изменяется вместе с updated_at)",
        ),
    ]

    def _mark_updated(self, now: datetime) -> None:
        """
        Обновляет время и повышает версию на один.

        Отклоняет время без часового пояса, раньше создания или предыдущего обновления.
        """
        candidate = self.__class__.model_validate(
            {
                **self.model_dump(),
                "updated_at": now,
                "version": self.version + 1,
            }
        )
        if (
            self.updated_at is not None
            and candidate.updated_at is not None
            and candidate.updated_at < self.updated_at
        ):
            raise InvalidDomainTimestampError()
        self._replace_state(candidate)
