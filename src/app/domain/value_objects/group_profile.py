from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from app.domain.base import DomainModel

Description = Annotated[str, Field(max_length=500)]
HexColor = Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")]


class MediaCrop(DomainModel):
    """Координаты кадра в долях ширины и высоты исходника."""

    x: float = Field(ge=0, le=1, strict=True)
    y: float = Field(ge=0, le=1, strict=True)
    width: float = Field(gt=0, le=1, strict=True)
    height: float = Field(gt=0, le=1, strict=True)

    @model_validator(mode="after")
    def within_source(self) -> Self:
        if self.x + self.width > 1 + 1e-9 or self.y + self.height > 1 + 1e-9:
            raise ValueError("Crop exceeds image boundaries")
        return self


class ColorBanner(DomainModel):
    kind: Literal["color"]
    color: HexColor


class GradientBanner(DomainModel):
    kind: Literal["gradient"]
    colors: tuple[HexColor, ...] = Field(min_length=2, max_length=4)
    format: Literal["linear", "radial", "corners"]
    angle: int = Field(ge=0, le=359, strict=True)


class CollectionBanner(DomainModel):
    kind: Literal["collection"]
    key: str = Field(pattern=r"^banner-(0[1-9]|1[0-6])$")


class FileBanner(DomainModel):
    kind: Literal["file"]
    object_id: UUID
    poster_id: UUID


Banner = Annotated[
    ColorBanner | GradientBanner | CollectionBanner | FileBanner,
    Field(discriminator="kind"),
]


class ImageSource(DomainModel):
    """Приватные данные автора для повторного кадрирования."""

    owner_id: UUID
    object_id: UUID
    crop: MediaCrop


class ProfileChange(DomainModel):
    """Переданные поля изменения карточки. Отсутствие поля сохраняет значение."""

    description: Description | None = Field(default=None)
    banner: Banner | None = Field(default=None)
    banner_source_id: UUID | None = Field(default=None)
    banner_crop: MediaCrop | None = Field(default=None)
    avatar_object_id: UUID | None = Field(default=None)
    avatar_source_id: UUID | None = Field(default=None)
    avatar_crop: MediaCrop | None = Field(default=None)

    @model_validator(mode="after")
    def validate_sources(self) -> Self:
        fields = self.model_fields_set
        if fields & {"banner_source_id", "banner_crop"} and "banner" not in fields:
            raise ValueError("Banner source requires banner")
        if isinstance(self.banner, FileBanner):
            if self.banner_source_id is None:
                raise ValueError("A file banner requires its original")
        elif self.banner_source_id is not None or self.banner_crop is not None:
            raise ValueError("Only a file banner can be cropped")
        if (
            fields & {"avatar_source_id", "avatar_crop"}
            and "avatar_object_id" not in fields
        ):
            raise ValueError("Avatar source requires avatar")
        if (self.avatar_source_id is None) != (self.avatar_crop is None):
            raise ValueError("Avatar source and crop must be supplied together")
        if self.avatar_source_id is not None and self.avatar_object_id is None:
            raise ValueError("Removed avatar cannot have a source")
        return self


class GroupProfile(DomainModel):
    """Настройки карточки группы сверх базовых полей диалога."""

    description: Description | None = Field(default=None)
    banner: Banner | None = Field(default=None)
    banner_source: ImageSource | None = Field(default=None)
    avatar_source: ImageSource | None = Field(default=None)

    @model_validator(mode="after")
    def validate_banner(self) -> Self:
        if self.banner_source is not None and not isinstance(self.banner, FileBanner):
            raise ValueError("Unexpected source for non-file banner")
        return self

    def changed(self, patch: ProfileChange, actor_id: UUID) -> Self:
        fields = patch.model_fields_set
        avatar_source, banner_source = self.avatar_source, self.banner_source
        if "avatar_object_id" in fields:
            avatar_source = (
                ImageSource(
                    owner_id=actor_id,
                    object_id=patch.avatar_source_id,
                    crop=patch.avatar_crop,
                )
                if patch.avatar_source_id and patch.avatar_crop
                else None
            )
        if "banner" in fields:
            banner_source = (
                ImageSource(
                    owner_id=actor_id,
                    object_id=patch.banner_source_id,
                    crop=patch.banner_crop,
                )
                if patch.banner_source_id and patch.banner_crop
                else None
            )
        return type(self)(
            description=patch.description
            if "description" in fields
            else self.description,
            banner=patch.banner if "banner" in fields else self.banner,
            avatar_source=avatar_source,
            banner_source=banner_source,
        )

    @field_validator("description")
    @classmethod
    def normalize_description(cls, value: str | None) -> str | None:
        return (value.strip() or None) if value else None
