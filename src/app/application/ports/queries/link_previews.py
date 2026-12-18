from typing import Protocol

from pydantic import Field

from app.application.dto.base import BaseDTO


class LinkPreview(BaseDTO):
    site: str = Field(min_length=1, max_length=253)
    title: str = Field(min_length=1, max_length=160)
    description: str = Field(max_length=360)
    publisher: str | None = Field(
        default=None, max_length=80, exclude_if=lambda value: value is None
    )
    player: str | None = Field(
        default=None, max_length=2048, exclude_if=lambda value: value is None
    )
    embedded: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    cover: str | None = Field(max_length=262144, pattern=r"^[a-zA-Z0-9+/]+={0,2}$")


class PreviewUnavailableError(Exception):
    """Внешнюю публикацию нельзя показать."""


class LinkPreviews(Protocol):
    async def get(self, url: str) -> LinkPreview: ...
