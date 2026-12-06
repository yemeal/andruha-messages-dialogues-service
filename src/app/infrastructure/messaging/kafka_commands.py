import json
import re
from base64 import b64encode
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)
from pydantic.alias_generators import to_camel

from app.application.exceptions.commands import CommandIntentConflictError
from app.domain.clock import utc_now
from app.domain.limits import MAX_MESSAGE_ATTACHMENTS, MAX_MESSAGE_TEXT_LENGTH

COMMAND_TOPIC = "messaging.commands.v1"
COMMAND_PRODUCER = "andruha-websocket-gateway-service"
CONSUMER_NAME = "andruha-messages-dialogues-service"
_UUID_FORMAT = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_DATE_TIME_FORMAT = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})",
    re.I,
)


def _as_uuid(value: object) -> UUID:
    if not isinstance(value, str) or not _UUID_FORMAT.fullmatch(value):
        raise ValueError("Expected a UUID string")
    return UUID(value)


def _as_client_message_id(value: object) -> UUID:
    result = _as_uuid(value)
    if result.version != 7 or str(result) != value:
        raise ValueError("Expected a canonical UUIDv7")
    return result


def _as_datetime(value: object) -> datetime:
    if not isinstance(value, str) or not _DATE_TIME_FORMAT.fullmatch(value):
        raise ValueError("Expected an RFC 3339 timestamp")
    return datetime.fromisoformat(value.upper())


WireUUID = Annotated[UUID, BeforeValidator(_as_uuid)]


class _WireModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, extra="forbid", strict=True, frozen=True
    )


class _AddressedPayload(_WireModel):
    user_id: WireUUID
    dialog_id: WireUUID


class SendPayload(_AddressedPayload):
    client_message_id: Annotated[UUID, BeforeValidator(_as_client_message_id)]
    text: Annotated[str, Field(max_length=MAX_MESSAGE_TEXT_LENGTH)] | None
    attachment_ids: list[WireUUID] = Field(max_length=MAX_MESSAGE_ATTACHMENTS)

    @model_validator(mode="after")
    def validate_content(self) -> Self:
        if not (self.text or self.attachment_ids):
            raise ValueError("Message content is required")
        if len(set(self.attachment_ids)) != len(self.attachment_ids):
            raise ValueError("Duplicate attachments")
        return self


class ReceiptPayload(_AddressedPayload):
    kind: Literal["DELIVERED", "READ"]
    through_message_id: WireUUID


class _CommandEnvelope(_WireModel):
    command_id: WireUUID
    schema_version: int
    issued_at: Annotated[AwareDatetime, BeforeValidator(_as_datetime)]
    producer: Literal["andruha-websocket-gateway-service"]
    correlation_id: WireUUID
    causation_id: WireUUID | None = None

    @model_validator(mode="after")
    def validate_causation(self) -> Self:
        if self.causation_id is None and "causation_id" in self.model_fields_set:
            raise ValueError("Null causationId is invalid")
        return self


class SendEnvelope(_CommandEnvelope):
    command_type: Literal["message.send.v1"]
    payload: SendPayload


class ReceiptEnvelope(_CommandEnvelope):
    command_type: Literal["receipt.advance.v1"]
    payload: ReceiptPayload


type CommandEnvelope = SendEnvelope | ReceiptEnvelope


@dataclass(frozen=True, slots=True)
class KafkaCommandRecord:
    topic: str
    partition: int
    offset: int
    key: bytes | None
    value: bytes | None


class _InvalidCommand(Exception):
    def __init__(self, code: str, stage: str) -> None:
        super().__init__(code)
        self.code = code
        self.stage = stage


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for name, value in pairs:
        if name in fields:
            raise ValueError("Duplicate JSON field")
        fields[name] = value
    return fields


def _decode(record: KafkaCommandRecord) -> CommandEnvelope:
    if record.value is None:
        raise _InvalidCommand("kafka.record.missing_value", "DECODE")
    try:
        raw = json.loads(record.value.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise _InvalidCommand("kafka.record.invalid_json", "DECODE") from error
    if not isinstance(raw, dict) or not isinstance(raw.get("commandType"), str):
        raise _InvalidCommand("kafka.command.invalid_envelope", "ENVELOPE_VALIDATION")
    version = raw.get("schemaVersion")
    if type(version) is not int or raw.get("producer") != COMMAND_PRODUCER:
        raise _InvalidCommand("kafka.command.invalid_envelope", "ENVELOPE_VALIDATION")
    command_type = raw["commandType"]
    if version != 1 or command_type not in ("message.send.v1", "receipt.advance.v1"):
        raise _InvalidCommand(
            "kafka.command.unsupported_version", "UNSUPPORTED_VERSION"
        )
    try:
        command = (
            SendEnvelope.model_validate(raw)
            if command_type == "message.send.v1"
            else ReceiptEnvelope.model_validate(raw)
        )
    except ValidationError as error:
        raise _InvalidCommand(
            "kafka.command.invalid_contract", "CONTRACT_VALIDATION"
        ) from error
    if record.key != str(command.payload.dialog_id).encode():
        raise _InvalidCommand("kafka.command.invalid_key", "CONTRACT_VALIDATION")
    return command


class KafkaCommandConsumer:
    """Обрабатывает одну запись и подтверждает следующий offset после её исхода."""

    def __init__(
        self,
        apply_command: Callable[[CommandEnvelope], Awaitable[None]],
        publish: Callable[[str, bytes | None, dict[str, object]], Awaitable[None]],
        commit: Callable[[str, int, int], Awaitable[None]],
    ) -> None:
        self._apply = apply_command
        self._publish = publish
        self._commit = commit

    async def handle(self, record: KafkaCommandRecord) -> None:
        if record.topic != COMMAND_TOPIC:
            raise ValueError("Unexpected command topic")
        try:
            command = _decode(record)
            await self._apply(command)
        except _InvalidCommand as error:
            await self._dead_letter(record, error)
        except CommandIntentConflictError:
            await self._dead_letter(
                record,
                _InvalidCommand("kafka.command.intent_conflict", "CONTRACT_VALIDATION"),
            )
        await self._commit(record.topic, record.partition, record.offset + 1)

    async def _dead_letter(
        self, record: KafkaCommandRecord, error: _InvalidCommand
    ) -> None:
        identity = uuid5(
            NAMESPACE_URL,
            f"andruha:kafka:dead-letter:{record.topic}:{record.partition}:{record.offset}",
        )
        await self._publish(
            record.topic + ".dlq",
            record.key,
            {
                "deadLetterId": str(identity),
                "failedAt": utc_now().isoformat(),
                "consumer": CONSUMER_NAME,
                "source": {
                    "topic": record.topic,
                    "partition": record.partition,
                    "offset": record.offset,
                    "keyBase64": b64encode(record.key).decode()
                    if record.key is not None
                    else None,
                },
                "failure": {
                    "code": error.code,
                    "stage": error.stage,
                    "retryable": False,
                },
                "originalValueBase64": b64encode(record.value or b"").decode(),
            },
        )
