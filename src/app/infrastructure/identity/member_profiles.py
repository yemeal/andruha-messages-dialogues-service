"""Пакетное чтение полей профиля с учётом прав запрашивающего пользователя."""

import asyncio
from itertools import batched
from uuid import UUID

import httpx2
from pydantic import TypeAdapter, ValidationError

from app.application.ports.identity.member_profiles import MemberProfile

PROFILE_BATCH_SIZE = 100
PROFILE_LOOKUP_TIMEOUT_SECONDS = 2

_PROFILES = TypeAdapter(list[MemberProfile])


class HTTPMemberProfiles:
    def __init__(self, client: httpx2.AsyncClient) -> None:
        self.client = client

    async def read(
        self, members: tuple[UUID, ...], viewer_credential: str
    ) -> tuple[MemberProfile, ...]:
        profiles = []
        try:
            async with asyncio.timeout(PROFILE_LOOKUP_TIMEOUT_SECONDS):
                for batch in batched(members, PROFILE_BATCH_SIZE, strict=False):
                    response = await self.client.post(
                        "/api/v1/profiles/batch",
                        headers={"Authorization": viewer_credential},
                        json={"user_ids": [str(uid) for uid in batch]},
                    )
                    response.raise_for_status()
                    profiles.extend(
                        profile
                        for profile in _PROFILES.validate_json(response.content)
                        if profile.user_id in batch
                    )
        except httpx2.HTTPError, OSError, TimeoutError, ValidationError:
            pass
        return tuple(profiles)
