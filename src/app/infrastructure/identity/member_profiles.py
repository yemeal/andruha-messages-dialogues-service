"""Viewer-scoped presentation fields from the Profile batch endpoint."""

from itertools import batched
from uuid import UUID

import httpx2
from pydantic import BaseModel, TypeAdapter, ValidationError

PROFILE_BATCH_SIZE = 100


class MemberProfile(BaseModel):
    user_id: UUID
    display_name: str
    avatar_key: str | None


_PROFILES = TypeAdapter(list[MemberProfile])


class HTTPMemberProfiles:
    def __init__(self, client: httpx2.AsyncClient) -> None:
        self.client = client

    async def read(
        self, members: tuple[UUID, ...], authorization: str
    ) -> tuple[MemberProfile, ...]:
        profiles = []
        for batch in batched(members, PROFILE_BATCH_SIZE, strict=False):
            try:
                response = await self.client.post(
                    "/api/v1/profiles/batch",
                    headers={"Authorization": authorization},
                    json={"user_ids": [str(uid) for uid in batch]},
                )
                response.raise_for_status()
                profiles.extend(
                    profile
                    for profile in _PROFILES.validate_json(response.content)
                    if profile.user_id in batch
                )
            except httpx2.HTTPError, OSError, TimeoutError, ValidationError:
                break
        return tuple(profiles)
