import unicodedata
from typing import Annotated, Any, Self

from pydantic import Field, field_validator

from app.domain.base import DomainModel
from app.domain.exceptions.messages import InvalidMessageTextError
from app.domain.limits import MAX_MESSAGE_TEXT_LENGTH


def normalize_message_text(value: str) -> str:
    """Приводит текст к NFC, единым переводам строк и убирает краевые пробелы."""
    return (
        unicodedata.normalize("NFC", value)
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .strip()
    )


class MessageText(DomainModel):
    """
    Нормализованный и проверенный текст сообщения.
    """

    value: Annotated[
        str,
        Field(
            description=(
                f"Нормализованный текст сообщения (1-{MAX_MESSAGE_TEXT_LENGTH} code points)."
            ),
        ),
    ]

    @field_validator("value", mode="before")
    @classmethod
    def _normalize_and_validate(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise InvalidMessageTextError()

        normalized = normalize_message_text(value)

        # Запрет пустых сообщений (включая состоящие только из пробелов)
        if not normalized:
            raise InvalidMessageTextError()

        if len(normalized) > MAX_MESSAGE_TEXT_LENGTH:
            raise InvalidMessageTextError()

        return normalized

    @classmethod
    def from_str(cls, value: str) -> Self:
        """Нормализует и проверяет текст сообщения из строки."""
        return cls(value=value)

    def __str__(self) -> str:
        return self.value

    def __len__(self) -> int:
        return len(self.value)

    def __repr__(self) -> str:
        return f"MessageText('{self.value}')"

    def __hash__(self) -> int:
        return hash(self.value)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, MessageText):
            return self.value == other.value
        return False
