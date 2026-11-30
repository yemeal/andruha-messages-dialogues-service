from typing import Protocol
from uuid import UUID

from pydantic import BaseModel


class MemberProfile(BaseModel):
    user_id: UUID
    display_name: str
    avatar_key: str | None


class MemberProfilesProtocol(Protocol):
    async def read(
        self, members: tuple[UUID, ...], viewer_credential: str
    ) -> tuple[MemberProfile, ...]: ...
