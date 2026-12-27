from datetime import datetime
from typing import Self
from uuid import UUID

from pydantic import Field

from app.application.dto.base import BaseDTO
from app.domain.aggregates.group_dialog import GroupDialog
from app.domain.value_objects.group_profile import GroupProfile


class GroupDialogDTO(BaseDTO):
    id: UUID
    title: str
    owner_id: UUID
    members: tuple[UUID, ...]
    avatar_object_id: UUID | None
    profile: GroupProfile = Field(
        default_factory=GroupProfile, exclude_if=lambda value: value == GroupProfile()
    )
    version: int
    created_at: datetime
    updated_at: datetime | None
    last_member_added_at: datetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @classmethod
    def from_domain(cls, group: GroupDialog) -> Self:
        return cls(
            id=group.id,
            title=group.title.value,
            profile=group.profile,
            owner_id=group.owner_id,
            members=tuple(sorted(group.members)),
            avatar_object_id=(
                group.avatar_object_id.value
                if group.avatar_object_id is not None
                else None
            ),
            version=group.version,
            created_at=group.created_at,
            updated_at=group.updated_at,
            last_member_added_at=group.last_member_added_at,
        )
