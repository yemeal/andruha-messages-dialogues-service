import asyncio
import json
from uuid import uuid7

import httpx2
import pytest

from app.infrastructure.identity.member_profiles import HTTPMemberProfiles


@pytest.mark.asyncio
async def test_profile_deadline_returns_batches_that_already_completed():
    users = tuple(uuid7() for _ in range(101))
    completed = users[0]

    async def profile(request):
        requested = json.loads(request.content)["user_ids"]
        if str(completed) not in requested:
            await asyncio.Event().wait()
        return httpx2.Response(
            200,
            json=[
                {"user_id": str(completed), "display_name": "Peer", "avatar_key": None}
            ],
        )

    async with (
        httpx2.AsyncClient(
            transport=httpx2.MockTransport(profile), base_url="http://profile"
        ) as client,
        asyncio.timeout(3),
    ):
        result = await HTTPMemberProfiles(client).read(users, "Bearer viewer")
    assert tuple(profile.user_id for profile in result) == (completed,)
