import json
from uuid import uuid7

import httpx2
import pytest

from app.infrastructure.identity.member_profiles import HTTPMemberProfiles


@pytest.mark.asyncio
async def test_profile_batches_keep_viewer_and_respect_profile_field_visibility():
    users = tuple(uuid7() for _ in range(201))
    batches = []

    def profile(request):
        assert request.url.path == "/api/v1/profiles/batch"
        assert request.headers["Authorization"] == "Bearer viewer"
        ids = json.loads(request.content)["user_ids"]
        batches.append(ids)
        return httpx2.Response(
            200,
            json=[
                {"user_id": u, "display_name": "Peer", "avatar_key": None} for u in ids
            ],
        )

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(profile), base_url="http://profile"
    ) as client:
        result = await HTTPMemberProfiles(client).read(users, "Bearer viewer")
    assert [len(batch) for batch in batches] == [100, 100, 1]
    assert tuple(p.user_id for p in result) == users
    assert all(p.avatar_key is None for p in result)
