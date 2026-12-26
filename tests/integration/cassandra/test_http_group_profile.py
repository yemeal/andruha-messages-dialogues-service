import json
from uuid import uuid7

import httpx2
import pytest

from app.entrypoints.http.main import create_app
from app.entrypoints.http.routers.dialogues import get_actor
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.object_storage import HTTPObjectStorage
from app.infrastructure.security.cursors import CursorCodec


def headers():
    return {"Idempotency-Key": str(uuid7())}


@pytest.mark.asyncio
async def test_group_profile_description_survives_reload_and_enforces_owner(
    cassandra_session,
):
    owner, member, dialog = (uuid7() for _ in range(3))
    actor = owner

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, member}

    def client():
        runtime = MessagingRuntime(
            cassandra_session, Identity(), None, CursorCodec(b"x" * 32)
        )
        app = create_app(runtime=runtime)
        app.dependency_overrides[get_actor] = lambda: actor
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        )

    root = "/api/v1/dialogues"
    path = f"{root}/{dialog}"
    key = headers()
    change = {"title": "Сборы", "description": "Утром\nhttps://example.com"}
    async with client() as http:
        created = await http.post(
            root + "/groups",
            headers={"Idempotency-Key": str(dialog)},
            json={"title": "Поход", "initialMemberIds": [str(member)]},
        )
        assert created.status_code == 200
        saved = await http.patch(path + "/group", headers=key, json=change)
        assert saved.status_code == 200
        assert saved.json()["version"] == 2
        assert saved.json()["description"] == change["description"]
    async with client() as http:
        replay = await http.patch(path + "/group", headers=key, json=change)
        assert replay.json() == saved.json()
        conflict = await http.patch(
            path + "/group", headers=key, json={"description": None}
        )
        assert conflict.status_code == 409
        actor = member
        denied = await http.patch(
            path + "/group", headers=headers(), json={"description": None}
        )
        assert denied.status_code == 403
        renamed = await http.patch(
            path + "/group", headers=headers(), json={"title": "Маршрут"}
        )
        assert renamed.status_code == 200
        group = (await http.get(path + "?view=groups-v1")).json()["group"]
        assert group["description"] == change["description"]
        assert group["title"] == "Маршрут"
        (card,) = (await http.get(root + "/?view=groups-v1")).json()["items"]
        assert card["group"] == group
        actor = owner
        invalid = await http.patch(
            path + "/group", headers=headers(), json={"description": "я" * 501}
        )
        assert invalid.status_code == 422
        cleared = await http.patch(
            path + "/group", headers=headers(), json={"description": None}
        )
        assert cleared.status_code == 200
        assert cleared.json().get("description") is None
        assert cleared.json()["version"] == 4
        transferred = await http.post(
            path + "/ownership", headers=headers(), json={"newOwnerId": str(member)}
        )
        assert transferred.status_code == 200
        replay_after_transfer = await http.patch(
            path + "/group", headers=key, json=change
        )
        assert replay_after_transfer.status_code == 200
        assert replay_after_transfer.json() == transferred.json()
        denied = await http.patch(path + "/group", headers=headers(), json=change)
        assert denied.status_code == 403


@pytest.mark.asyncio
async def test_group_media_tickets_hide_originals_and_verify_owner(cassandra_session):
    owner, member, dialog = (uuid7() for _ in range(3))
    actor = owner
    avatar, source, banner, poster, original = (str(uuid7()) for _ in range(5))
    crop = {"x": 0.1, "y": 0.1, "width": 0.7, "height": 0.7}
    image = {"kind": "file", "object_id": banner, "poster_id": poster}
    patch = {
        "banner": image,
        "bannerSourceId": original,
        "bannerCrop": crop,
        "avatarObjectId": avatar,
        "avatarSourceId": source,
        "avatarCrop": crop,
    }
    issued = []

    class Identity:
        async def require_registered_many(self, user_ids):
            assert set(user_ids) == {owner, member}

    def storage(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        if request.url.path.endswith("/validate-profile-banner"):
            expected = {
                "ownerId": str(owner),
                "sourceObjectId": original,
                "objectId": banner,
                "posterId": poster,
            }
            if body != expected:
                return httpx2.Response(404)
            return httpx2.Response(200, json={"ready": True, "crop": crop})
        if request.url.path.endswith("/validate-use"):
            assert body["ownerId"] == str(owner)
            assert body["purpose"] == "avatar"
            assert set(body["objectIds"]) == {avatar, source}
            return httpx2.Response(
                200,
                json=[
                    {
                        "objectId": item,
                        "mediaType": "image/png",
                        "sizeBytes": 3,
                        "sha256Base64": "ungWv48Bz+pBQUDeXa4iI7ADYaOWF3qctBD/YfIAFa0=",
                    }
                    for item in body["objectIds"]
                ],
            )
        assert request.url.path.endswith("/download-ticket")
        issued.append((request.url.path.split("/")[-2], body["purpose"]))
        return httpx2.Response(
            200,
            json={
                "url": "https://minio.invalid/image",
                "expiresAt": "2027-01-01T04:05:00Z",
            },
        )

    root = "/api/v1/dialogues"
    path = f"{root}/{dialog}"
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(storage), base_url="http://objects"
    ) as media:
        runtime = MessagingRuntime(
            cassandra_session,
            Identity(),
            None,
            CursorCodec(b"x" * 32),
            object_storage=HTTPObjectStorage(media),
        )
        app = create_app(runtime=runtime)
        app.dependency_overrides[get_actor] = lambda: actor
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://messages"
        ) as http:
            created = await http.post(
                root + "/groups",
                headers={"Idempotency-Key": str(dialog)},
                json={"title": "Поход", "initialMemberIds": [str(member)]},
            )
            assert created.status_code == 200
            saved = await http.patch(path + "/group", headers=headers(), json=patch)
            assert saved.status_code == 200
            for field, value in patch.items():
                assert saved.json()[field] == value
            assert saved.json()["version"] == 2
            mismatch = {**patch, "bannerSourceId": str(uuid7())}
            assert (
                await http.patch(path + "/group", headers=headers(), json=mismatch)
            ).status_code == 422
            for kind in ("avatar", "banner"):
                assert (
                    await http.get(f"{path}/{kind}/source/download")
                ).status_code == 200
            actor = member
            public = (await http.get(path + "?view=groups-v1")).json()["group"]
            assert public["banner"] == image
            assert public["avatarObjectId"] == avatar
            for field in (
                "avatarSourceId",
                "avatarCrop",
                "bannerSourceId",
                "bannerCrop",
            ):
                assert public.get(field) is None
            for kind in ("avatar", "banner"):
                assert (
                    await http.get(f"{path}/{kind}/source/download")
                ).status_code == 404
            assert (
                await http.delete(path + "/avatar", headers=headers())
            ).status_code == 403
            assert (
                await http.put(
                    path + "/avatar", headers=headers(), json={"objectId": avatar}
                )
            ).status_code == 403
            for item in (banner, poster):
                assert (
                    await http.get(path + "/banner/download?objectId=" + item)
                ).status_code == 200
            assert (
                await http.get(path + "/banner/download?objectId=" + original)
            ).status_code == 404
            assert issued == [
                (source, "avatar"),
                (original, "profile_banner_source"),
                (banner, "profile_banner"),
                (poster, "profile_banner"),
            ]
            actor = owner
            transferred = await http.post(
                path + "/ownership", headers=headers(), json={"newOwnerId": str(member)}
            )
            assert transferred.status_code == 200
            actor = member
            for kind in ("avatar", "banner"):
                assert (
                    await http.get(f"{path}/{kind}/source/download")
                ).status_code == 404
            assert (
                await http.get(path + "/banner/download?objectId=" + banner)
            ).status_code == 200
            gradient = {
                "kind": "gradient",
                "format": "corners",
                "angle": 45,
                "colors": ["#334455", "#112233"],
            }
            updated = await http.patch(
                path + "/group", headers=headers(), json={"banner": gradient}
            )
            assert updated.json()["banner"] == gradient
            assert updated.json()["avatarObjectId"] == avatar
            assert (
                await http.get(path + "/banner/download?objectId=" + banner)
            ).status_code == 404
            removed = await http.patch(
                path + "/group",
                headers=headers(),
                json={"banner": None, "avatarObjectId": None},
            )
            assert removed.status_code == 200
            assert removed.json().get("banner") is None
            assert removed.json()["avatarObjectId"] is None
