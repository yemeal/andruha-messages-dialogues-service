import pytest

from app.entrypoints.http.main import create_app


@pytest.mark.parametrize(
    ("resource", "method", "field"),
    [("group", "patch", "title"), ("ownership", "post", "newOwnerId")],
)
def test_management_contract_requires_key_and_only_the_command_input(
    resource, method, field
):
    api = create_app().openapi()
    operation = api["paths"]["/api/v1/dialogues/{dialog_id}/" + resource][method]
    key = next(p for p in operation["parameters"] if p["name"] == "Idempotency-Key")
    assert (key["in"], key["required"], key["schema"]["format"]) == (
        "header",
        True,
        "uuid7",
    )
    body = operation["requestBody"]["content"]["application/json"]["schema"]
    schema = api["components"]["schemas"][body["$ref"].split("/")[-1]]
    if resource == "group":
        assert not schema.get("required")
        assert set(schema["properties"]) == {
            field,
            "description",
            "banner",
            "bannerSourceId",
            "bannerCrop",
            "avatarObjectId",
            "avatarSourceId",
            "avatarCrop",
        }
    else:
        assert schema["required"] == [field]
        assert list(schema["properties"]) == [field]
    assert schema["additionalProperties"] is False


def test_group_detail_view_is_opt_in_and_preserves_original_schema():
    api = create_app().openapi()
    operation = api["paths"]["/api/v1/dialogues/{dialog_id}"]["get"]
    view = next(p["schema"] for p in operation["parameters"] if p["name"] == "view")
    assert view["default"] == "v1"
    assert set(view["enum"]) == {"v1", "groups-v1"}
    body = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert {item["$ref"].split("/")[-1] for item in body["anyOf"]} == {
        "GroupDetailResponse",
        "DialogResponse",
    }
    schemas = api["components"]["schemas"]
    assert {"group", "profiles"} <= set(schemas["GroupDetailResponse"]["required"])
    assert "profiles" not in schemas["DialogResponse"]["properties"]
