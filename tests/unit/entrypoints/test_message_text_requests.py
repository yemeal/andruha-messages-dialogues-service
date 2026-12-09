import pytest
from pydantic import ValidationError

from app.domain.value_objects.message_text import MessageText
from app.entrypoints.http.routers.dialogues import EditTextRequest, SendTextRequest


@pytest.mark.parametrize(
    ("request_model", "other_fields"),
    [
        (SendTextRequest, {"clientMessageId": "01900000-0000-7000-8000-000000000001"}),
        (EditTextRequest, {}),
    ],
)
def test_send_and_edit_measure_the_normalized_message_text(request_model, other_fields):
    decomposed = "e\u0301" * 4096
    request = request_model.model_validate({"text": decomposed, **other_fields})
    assert MessageText.from_str(request.text).value == "\u00e9" * 4096

    with pytest.raises(ValidationError):
        request_model.model_validate({"text": decomposed + "x", **other_fields})
