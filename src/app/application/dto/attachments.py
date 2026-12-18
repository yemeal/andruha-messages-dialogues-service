from pydantic import ConfigDict
from pydantic.alias_generators import to_camel

from app.domain.value_objects.message_content import AttachmentSnapshot


class AttachmentSnapshotDTO(AttachmentSnapshot):
    """Проверенные метаданные вложения в HTTP и Kafka."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        serialize_by_alias=True,
    )
