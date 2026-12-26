"""HTTP API диалогов и сообщений с идентификацией пользователя по проверенному JWT."""

from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import (
    APIRouter,
    Body,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from pydantic import (
    UUID7,
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)
from pydantic.alias_generators import to_camel

from app.application.commands.dialogues.create_direct.command import (
    CreateDirectDialogCommand,
)
from app.application.commands.dialogues.create_saved.command import (
    CreateSavedDialogCommand,
)
from app.application.commands.groups.add_member.command import AddGroupMemberCommand
from app.application.commands.groups.advance_receipt.command import ReceiptKind
from app.application.commands.groups.change_avatar.command import (
    ChangeGroupAvatarCommand,
)
from app.application.commands.groups.create_group.command import (
    CreateGroupDialogCommand,
)
from app.application.commands.groups.edit_message.command import EditMessageTextCommand
from app.application.commands.groups.leave_group.command import LeaveGroupCommand
from app.application.commands.groups.remove_avatar.command import (
    RemoveGroupAvatarCommand,
)
from app.application.commands.groups.remove_member.command import (
    RemoveGroupMemberCommand,
)
from app.application.commands.groups.rename import RenameGroupDialogCommand
from app.application.commands.groups.transfer_ownership import (
    TransferGroupOwnershipCommand,
)
from app.application.commands.messaging.advance_receipt_facade import (
    AdvanceReceiptFacadeCommand,
)
from app.application.commands.messaging.delete_message.command import (
    DeleteMessageCommand,
)
from app.application.commands.messaging.send_message_facade import (
    SendMessageFacadeCommand,
)
from app.application.dto.attachments import AttachmentSnapshotDTO
from app.application.dto.dialogues import DialogSummary
from app.application.dto.groups import GroupDialogDTO
from app.application.dto.messages import (
    MessageDTO,
    MessageSnapshotDTO,
    MessageTombstoneDTO,
)
from app.application.dto.receipts import ReceiptCheckpointDTO, ReceiptWatermarkDTO
from app.application.dto.sync import SyncEntry
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.ports.objects.attachments import MediaVariant
from app.application.ports.queries.link_previews import (
    LinkPreview,
    PreviewUnavailableError,
)
from app.application.queries.dialogues.get_attachment_download.query import (
    GetAttachmentDownloadQuery,
)
from app.application.queries.dialogues.get_dialog_by_id.query import GetDialogByIdQuery
from app.application.queries.dialogues.get_dialog_list.query import GetDialogListQuery
from app.application.queries.dialogues.get_link_preview.query import GetLinkPreviewQuery
from app.application.queries.dialogues.get_message_by_id.query import (
    GetMessageByIdQuery,
)
from app.application.queries.dialogues.get_message_history.query import (
    GetMessageHistoryQuery,
)
from app.application.queries.dialogues.get_message_readers.query import (
    GetMessageReadersQuery,
)
from app.application.queries.dialogues.get_shared_content.query import (
    GetSharedContentQuery,
)
from app.application.queries.dialogues.get_sync_events.query import GetSyncEventsQuery
from app.application.queries.dialogues.get_thumbnail_tickets.query import (
    MAX_THUMBNAILS,
    GetThumbnailTicketsQuery,
    ThumbnailFailure,
)
from app.application.queries.groups.get_avatar_download.query import (
    GetAvatarDownloadQuery,
)
from app.application.queries.groups.get_group_by_id.query import GetGroupByIdQuery
from app.application.queries.limits import MAX_PAGE_SIZE
from app.domain.limits import (
    MAX_GROUP_MEMBERS,
    MAX_GROUP_TITLE_LENGTH,
    MAX_MESSAGE_ATTACHMENTS,
    MAX_MESSAGE_TEXT_LENGTH,
)
from app.domain.policies.message_delivery import MessageDeliveryStatus
from app.domain.policies.shared_content import SharedKind
from app.domain.value_objects.group_profile import (
    Banner,
    Description,
    MediaCrop,
    ProfileChange,
)
from app.domain.value_objects.message_text import normalize_message_text
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.security.access_tokens import InvalidAccessTokenError

router = APIRouter(prefix="/api/v1/dialogues", tags=["dialogues"])


class HTTPModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )


class CreateDirectRequest(HTTPModel):
    peer_id: UUID


class CreateGroupRequest(HTTPModel):
    title: str
    initial_member_ids: tuple[UUID, ...] = Field(
        default=(), max_length=MAX_GROUP_MEMBERS
    )


class AddMemberRequest(HTTPModel):
    user_id: UUID


class RenameGroupRequest(HTTPModel):
    title: str | None = Field(
        default=None, min_length=1, max_length=MAX_GROUP_TITLE_LENGTH
    )
    description: Description | None = Field(default=None)
    banner: Banner | None = Field(default=None)
    banner_source_id: UUID | None = Field(default=None)
    banner_crop: MediaCrop | None = Field(default=None)
    avatar_object_id: UUID | None = Field(default=None)
    avatar_source_id: UUID | None = Field(default=None)
    avatar_crop: MediaCrop | None = Field(default=None)

    def changes(self) -> ProfileChange | None:
        values = self.model_dump(exclude_unset=True, exclude={"title"})
        return ProfileChange.model_validate(values) if values else None

    @model_validator(mode="after")
    def validate_changes(self) -> Self:
        if not self.model_fields_set or (
            "title" in self.model_fields_set and self.title is None
        ):
            raise ValueError(
                "Provide a group change and a non-empty title if specified"
            )
        self.changes()
        return self


class TransferOwnershipRequest(HTTPModel):
    new_owner_id: UUID


class SetAvatarRequest(HTTPModel):
    object_id: UUID


class DownloadTicketResponse(HTTPModel):
    url: str
    expires_at: datetime


class ThumbnailRequest(HTTPModel):
    message_id: UUID
    object_id: UUID


class ThumbnailError(HTTPModel):
    code: ThumbnailFailure


class GroupResponse(HTTPModel):
    dialog_id: UUID
    kind: Literal["GROUP"]
    title: str
    owner_id: UUID
    participant_ids: tuple[UUID, ...]
    version: int
    avatar_object_id: UUID | None
    description: Description | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    banner: Banner | None = Field(default=None, exclude_if=lambda value: value is None)
    banner_source_id: UUID | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    banner_crop: MediaCrop | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    avatar_source_id: UUID | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    avatar_crop: MediaCrop | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    created_at: datetime
    last_member_added_at: datetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @classmethod
    def from_dto(cls, group: GroupDialogDTO, actor: UUID | None = None) -> Self:
        avatar = group.profile.avatar_source
        banner = group.profile.banner_source
        if not avatar or avatar.owner_id != actor or group.owner_id != actor:
            avatar = None
        if not banner or banner.owner_id != actor or group.owner_id != actor:
            banner = None
        return cls(
            dialog_id=group.id,
            kind="GROUP",
            title=group.title,
            owner_id=group.owner_id,
            participant_ids=group.members,
            version=group.version,
            avatar_object_id=group.avatar_object_id,
            description=group.profile.description,
            banner=group.profile.banner,
            banner_source_id=banner.object_id if banner else None,
            banner_crop=banner.crop if banner else None,
            avatar_source_id=avatar.object_id if avatar else None,
            avatar_crop=avatar.crop if avatar else None,
            created_at=group.created_at,
            last_member_added_at=group.last_member_added_at,
        )


def check_normalized_text_length(text: str) -> str:
    if len(normalize_message_text(text)) > MAX_MESSAGE_TEXT_LENGTH:
        raise ValueError(
            f"Normalized text exceeds {MAX_MESSAGE_TEXT_LENGTH} characters"
        )
    return text


MessageTextInput = Annotated[
    str,
    AfterValidator(check_normalized_text_length),
    Field(description=f"До {MAX_MESSAGE_TEXT_LENGTH} символов после нормализации."),
]


class SendTextRequest(HTTPModel):
    client_message_id: UUID
    text: MessageTextInput = Field(min_length=1)


class SendAttachmentsRequest(HTTPModel):
    client_message_id: UUID
    text: MessageTextInput | None = Field(default=None)
    attachment_ids: tuple[UUID, ...] = Field(max_length=MAX_MESSAGE_ATTACHMENTS)


class EditTextRequest(HTTPModel):
    text: MessageTextInput | None


class AdvanceReceiptRequest(HTTPModel):
    kind: ReceiptKind
    through_message_id: UUID


class ReceiptCheckpointResponse(HTTPModel):
    message_id: UUID
    position: int

    @classmethod
    def from_dto(cls, value: ReceiptCheckpointDTO | None) -> Self | None:
        if value is None:
            return None
        return cls(message_id=value.message_id, position=value.position)


class ReceiptWatermarkResponse(HTTPModel):
    watermark_id: UUID
    dialog_id: UUID
    reader_id: UUID
    status_version: int
    delivered_through: ReceiptCheckpointResponse | None
    read_through: ReceiptCheckpointResponse | None

    @classmethod
    def from_dto(cls, value: ReceiptWatermarkDTO) -> Self:
        return cls(
            watermark_id=value.id,
            dialog_id=value.dialog_id,
            reader_id=value.user_id,
            status_version=value.version,
            delivered_through=ReceiptCheckpointResponse.from_dto(
                value.delivered_through
            ),
            read_through=ReceiptCheckpointResponse.from_dto(value.read_through),
        )


class AdvanceReceiptResponse(HTTPModel):
    watermark: ReceiptWatermarkResponse
    changed: bool


class MessageReaderResponse(HTTPModel):
    reader_id: UUID
    status_version: int


class MessageReadersResponse(HTTPModel):
    items: tuple[MessageReaderResponse, ...]
    next_cursor: str | None


class MessageResponse(HTTPModel):
    message_id: UUID
    dialog_id: UUID
    sender_id: UUID
    client_message_id: UUID
    text: str | None
    attachment_ids: tuple[UUID, ...]
    position: int
    version: int
    sent_at: datetime
    edited_at: datetime | None
    is_edited: bool
    attachments: tuple[AttachmentSnapshotDTO, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    delivery_status: MessageDeliveryStatus | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @classmethod
    def from_dto(
        cls, message: MessageDTO, delivery_status: MessageDeliveryStatus | None = None
    ) -> Self:
        return cls(
            message_id=message.id,
            dialog_id=message.dialog_id,
            sender_id=message.sender_id,
            client_message_id=message.client_message_id,
            text=message.text,
            attachment_ids=message.attachment_ids,
            position=message.position,
            version=message.version,
            sent_at=message.created_at,
            edited_at=message.edited_at,
            is_edited=message.is_edited,
            attachments=message.attachments,
            delivery_status=delivery_status,
        )


class TombstoneResponse(HTTPModel):
    message_id: UUID
    dialog_id: UUID
    position: int
    version: int
    is_deleted: Literal[True] = True

    @classmethod
    def from_dto(cls, message: MessageTombstoneDTO) -> Self:
        return cls(
            message_id=message.id,
            dialog_id=message.dialog_id,
            position=message.position,
            version=message.version,
        )


type MessageSnapshotResponse = MessageResponse | TombstoneResponse
MessageView = Annotated[Literal["v1", "tombstones-v1"], Query(alias="messageView")]


def message_response(
    message: MessageSnapshotDTO,
    view: MessageView,
    delivery_status: MessageDeliveryStatus | None = None,
) -> MessageSnapshotResponse:
    if isinstance(message, MessageTombstoneDTO):
        if view == "tombstones-v1":
            return TombstoneResponse.from_dto(message)
        if message.legacy_message is None:
            raise StorageUnavailableError("Deleted message metadata is unavailable")
        return MessageResponse.from_dto(message.legacy_message)
    return MessageResponse.from_dto(message, delivery_status)


class DialogResponse(HTTPModel):
    dialog_id: UUID
    kind: str
    participant_ids: tuple[UUID, ...]
    created_at: datetime
    last_position: int
    last_message: MessageSnapshotResponse | None = Field(default=None)

    @classmethod
    def from_dto(cls, dialog: DialogSummary, message_view: MessageView = "v1") -> Self:
        return cls(
            dialog_id=dialog.id,
            kind=dialog.kind,
            participant_ids=dialog.participant_ids,
            created_at=dialog.created_at,
            last_position=dialog.last_position,
            last_message=message_response(dialog.last_message, message_view)
            if dialog.last_message
            else None,
        )


class MemberProfileResponse(HTTPModel):
    user_id: UUID
    display_name: str
    avatar_key: str | None


class GroupCardResponse(DialogResponse):
    group: GroupResponse


class GroupDetailResponse(GroupCardResponse):
    profiles: tuple[MemberProfileResponse, ...]


class CreatedResponse(HTTPModel):
    dialog: DialogResponse
    created: bool


class SentResponse(HTTPModel):
    message: MessageSnapshotResponse


class HistoryResponse(HTTPModel):
    items: tuple[MessageSnapshotResponse, ...]
    next_cursor: str | None


class LinkPreviewRequest(HTTPModel):
    message_id: UUID
    version: int = Field(ge=1)
    ordinal: int = Field(ge=0, le=65535)


class SharedItemResponse(HTTPModel):
    message_id: UUID
    sender_id: UUID
    sent_at: datetime
    position: int
    version: int
    kind: SharedKind
    ordinal: int
    object_id: UUID | None
    url: str | None
    attachment: AttachmentSnapshotDTO | None


class SharedResponse(HTTPModel):
    items: tuple[SharedItemResponse, ...]
    next_cursor: str | None


class DialogsResponse(HTTPModel):
    items: tuple[GroupCardResponse | DialogResponse, ...]
    next_cursor: str | None


class SendRejectionResponse(HTTPModel):
    client_message_id: UUID
    code: str


class SendConfirmationResponse(HTTPModel):
    client_message_id: UUID


def deleted_send_confirmation(
    item: SyncEntry, actor: UUID
) -> SendConfirmationResponse | None:
    message = item.message
    if item.type != "message.persisted.v1" or not isinstance(
        message, MessageTombstoneDTO
    ):
        return None
    author_snapshot = message.legacy_message
    if author_snapshot is None or author_snapshot.sender_id != actor:
        return None
    return SendConfirmationResponse(client_message_id=author_snapshot.client_message_id)


class SyncResponseEntry(HTTPModel):
    sequence: int
    event_id: UUID
    type: str
    dialog_id: UUID
    message: MessageSnapshotResponse | None
    receipt: ReceiptWatermarkResponse | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    send_rejection: SendRejectionResponse | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    send_confirmation: SendConfirmationResponse | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SyncResponse(HTTPModel):
    items: tuple[SyncResponseEntry, ...]
    cursor: str
    has_more: bool


def get_runtime(request: Request) -> MessagingRuntime:
    runtime = getattr(request.app.state, "messaging_runtime", None)
    if not isinstance(runtime, MessagingRuntime):
        raise HTTPException(503, "messaging role is not enabled")
    return runtime


Runtime = Annotated[MessagingRuntime, Depends(get_runtime)]


def get_actor(
    runtime: Runtime, authorization: Annotated[str | None, Header()] = None
) -> UUID:
    if authorization is None or not authorization.startswith("Bearer "):
        raise HTTPException(
            401, "invalid access token", headers={"WWW-Authenticate": "Bearer"}
        )
    try:
        return runtime.verifier.verify(authorization[7:])
    except InvalidAccessTokenError as error:
        raise HTTPException(
            401, "invalid access token", headers={"WWW-Authenticate": "Bearer"}
        ) from error


Actor = Annotated[UUID, Depends(get_actor)]
Limit = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]
Cursor = Annotated[str | None, Query(max_length=2048)]
View = Literal["v1", "groups-v1"]
ReceiptView = Annotated[Literal["watermarks-v1"] | None, Query(alias="receiptView")]
SendView = Annotated[Literal["confirmations-v1"] | None, Query(alias="sendView")]


@router.post("/groups", response_model=GroupResponse)
async def create_group(
    body: CreateGroupRequest,
    actor: Actor,
    runtime: Runtime,
    idempotency_key: Annotated[UUID7, Header(alias="Idempotency-Key")],
) -> GroupResponse:
    await runtime.create_group(
        CreateGroupDialogCommand(
            command_id=idempotency_key,
            actor_id=actor,
            title=body.title,
            initial_member_ids=body.initial_member_ids,
        )
    )
    return await current_group(runtime, actor, idempotency_key)


@router.post("/{dialog_id}/members", response_model=GroupResponse)
async def add_member(
    dialog_id: UUID,
    body: AddMemberRequest,
    actor: Actor,
    runtime: Runtime,
    idempotency_key: Annotated[UUID7, Header(alias="Idempotency-Key")],
) -> GroupResponse:
    await runtime.add_group_member(
        AddGroupMemberCommand(
            command_id=idempotency_key,
            actor_id=actor,
            dialog_id=dialog_id,
            user_id=body.user_id,
        )
    )
    return await current_group(runtime, actor, dialog_id)


@router.delete(
    "/{dialog_id}/members/{user_id}", status_code=204, response_class=Response
)
async def remove_member(
    dialog_id: UUID,
    user_id: UUID,
    actor: Actor,
    runtime: Runtime,
    idempotency_key: Annotated[UUID7, Header(alias="Idempotency-Key")],
) -> Response:
    await runtime.remove_group_member(
        RemoveGroupMemberCommand(
            dialog_id=dialog_id,
            user_id=user_id,
            actor_id=actor,
            command_id=idempotency_key,
        )
    )
    return Response(status_code=204)


@router.post("/{dialog_id}/leave", status_code=204, response_class=Response)
async def leave_group(
    dialog_id: UUID,
    actor: Actor,
    runtime: Runtime,
    idempotency_key: Annotated[UUID7, Header(alias="Idempotency-Key")],
    body: Annotated[None, Body()] = None,
) -> Response:
    await runtime.leave_group(
        LeaveGroupCommand(
            dialog_id=dialog_id, actor_id=actor, command_id=idempotency_key
        )
    )
    return Response(status_code=204)


@router.patch("/{dialog_id}/group", response_model=GroupResponse)
async def rename_group(
    dialog_id: UUID,
    body: RenameGroupRequest,
    actor: Actor,
    runtime: Runtime,
    idempotency_key: Annotated[UUID7, Header(alias="Idempotency-Key")],
) -> GroupResponse:
    await runtime.rename_group(
        RenameGroupDialogCommand(
            command_id=idempotency_key,
            actor_id=actor,
            dialog_id=dialog_id,
            new_title=body.title,
            profile_change=body.changes(),
        )
    )
    return await current_group(runtime, actor, dialog_id)


@router.post("/{dialog_id}/ownership", response_model=GroupResponse)
async def transfer_ownership(
    dialog_id: UUID,
    body: TransferOwnershipRequest,
    actor: Actor,
    runtime: Runtime,
    idempotency_key: Annotated[UUID7, Header(alias="Idempotency-Key")],
) -> GroupResponse:
    await runtime.transfer_ownership(
        TransferGroupOwnershipCommand(
            command_id=idempotency_key,
            actor_id=actor,
            dialog_id=dialog_id,
            new_owner_id=body.new_owner_id,
        )
    )
    return await current_group(runtime, actor, dialog_id)


async def current_group(
    runtime: MessagingRuntime, actor: UUID, dialog_id: UUID
) -> GroupResponse:
    group = await runtime.get_group_by_id(
        GetGroupByIdQuery(actor_id=actor, dialog_id=dialog_id)
    )
    return GroupResponse.from_dto(group, actor)


@router.post("/direct", response_model=CreatedResponse)
async def create_direct(
    body: CreateDirectRequest,
    actor: Actor,
    runtime: Runtime,
    response: Response,
    message_view: MessageView = "v1",
) -> CreatedResponse:
    result = await runtime.create_direct(
        CreateDirectDialogCommand(actor_id=actor, peer_id=body.peer_id)
    )
    response.status_code = 201 if result.created else 200
    dialog = await runtime.get_dialog_by_id(
        GetDialogByIdQuery(actor_id=actor, dialog_id=result.dialog.id)
    )
    return CreatedResponse(
        dialog=DialogResponse.from_dto(dialog, message_view), created=result.created
    )


@router.post("/saved", response_model=CreatedResponse)
async def create_saved(
    actor: Actor, runtime: Runtime, response: Response, message_view: MessageView = "v1"
) -> CreatedResponse:
    result = await runtime.create_saved(CreateSavedDialogCommand(actor_id=actor))
    response.status_code = 201 if result.created else 200
    dialog = await runtime.get_dialog_by_id(
        GetDialogByIdQuery(actor_id=actor, dialog_id=result.dialog.id)
    )
    return CreatedResponse(
        dialog=DialogResponse.from_dto(dialog, message_view), created=result.created
    )


@router.get("/sync", response_model=SyncResponse)
async def sync(
    actor: Actor,
    runtime: Runtime,
    response: Response,
    cursor: Cursor = None,
    limit: Limit = 50,
    view: View = "v1",
    message_view: MessageView = "v1",
    receipt_view: ReceiptView = None,
    send_view: SendView = None,
) -> SyncResponse:
    response.headers["Cache-Control"] = "no-store"
    scope = "sync:sequence:asc" if view == "v1" else "sync:sequence:asc:groups-v1"
    if receipt_view is not None:
        scope += f":{receipt_view}"
    decoded = runtime.cursors.decode(cursor, actor, scope) if cursor else None
    batch = await runtime.get_sync_events(
        GetSyncEventsQuery(
            actor_id=actor,
            after=decoded.after if decoded else 0,
            through=decoded.through if decoded else None,
            limit=limit,
            include_groups=view == "groups-v1",
            include_receipts=receipt_view is not None,
        )
    )
    after = batch.scanned_through
    more = after < batch.through
    return SyncResponse(
        items=tuple(
            SyncResponseEntry(
                sequence=item.sequence,
                event_id=item.event_id,
                type=item.type,
                dialog_id=item.dialog_id,
                message=message_response(item.message, message_view)
                if item.message
                else None,
                receipt=ReceiptWatermarkResponse.from_dto(item.receipt)
                if item.receipt is not None
                else None,
                send_rejection=SendRejectionResponse(
                    client_message_id=item.send_rejection.client_message_id,
                    code=item.send_rejection.code,
                )
                if item.send_rejection is not None
                else None,
                send_confirmation=deleted_send_confirmation(item, actor)
                if send_view is not None and message_view == "tombstones-v1"
                else None,
            )
            for item in batch.items
        ),
        cursor=runtime.cursors.encode(
            actor,
            scope,
            after=after,
            through=batch.through if more else None,
        ),
        has_more=more,
    )


@router.get("/", response_model=DialogsResponse)
async def dialogs(
    actor: Actor,
    runtime: Runtime,
    response: Response,
    cursor: Cursor = None,
    limit: Limit = 50,
    view: View = "v1",
    message_view: MessageView = "v1",
) -> DialogsResponse:
    response.headers["Cache-Control"] = "private, no-store"
    scope = "dialogs:created:asc" if view == "v1" else "dialogs:created:asc:groups-v1"
    decoded = runtime.cursors.decode(cursor, actor, scope) if cursor else None
    batch = await runtime.get_dialog_list(
        GetDialogListQuery(
            actor_id=actor,
            after=decoded.after if decoded else 0,
            through=decoded.through if decoded else None,
            limit=limit,
            include_groups=view == "groups-v1",
        )
    )
    more = batch.through < batch.upper
    items: list[GroupCardResponse | DialogResponse] = []
    for item in batch.items:
        card = DialogResponse.from_dto(item, message_view)
        if item.group is not None:
            items.append(
                GroupCardResponse(
                    **card.model_dump(), group=GroupResponse.from_dto(item.group, actor)
                )
            )
        else:
            items.append(card)
    return DialogsResponse(
        items=tuple(items),
        next_cursor=runtime.cursors.encode(
            actor, scope, after=batch.through, through=batch.upper
        )
        if more
        else None,
    )


@router.get("/{dialog_id}", response_model=GroupDetailResponse | DialogResponse)
async def dialog(
    dialog_id: UUID,
    actor: Actor,
    runtime: Runtime,
    response: Response,
    authorization: Annotated[str | None, Header()] = None,
    view: View = "v1",
    message_view: MessageView = "v1",
    include_profiles: Annotated[bool, Query(alias="includeProfiles")] = True,
) -> DialogResponse:
    response.headers["Cache-Control"] = "private, no-store"
    detail = await runtime.get_dialog_by_id.detail(
        GetDialogByIdQuery(actor_id=actor, dialog_id=dialog_id),
        viewer_credential=authorization
        if view == "groups-v1" and include_profiles
        else None,
    )
    value = detail.dialog
    card = DialogResponse.from_dto(value, message_view)
    if view == "groups-v1" and value.group is not None:
        group = GroupResponse.from_dto(value.group, actor)
        return GroupDetailResponse(
            **card.model_dump(),
            group=group,
            profiles=tuple(
                MemberProfileResponse.model_validate(profile, from_attributes=True)
                for profile in detail.profiles
                if profile.user_id in group.participant_ids
            ),
        )
    return card


@router.post("/{dialog_id}/messages", response_model=SentResponse)
async def send(
    dialog_id: UUID,
    body: SendTextRequest | SendAttachmentsRequest,
    actor: Actor,
    runtime: Runtime,
    response: Response,
    message_view: MessageView = "v1",
) -> SentResponse:
    response.headers["Cache-Control"] = "private, no-store"
    result = await runtime.send_message(
        SendMessageFacadeCommand(
            dialog_id=dialog_id,
            actor_id=actor,
            client_message_id=body.client_message_id,
            text=body.text,
            attachment_ids=body.attachment_ids
            if isinstance(body, SendAttachmentsRequest)
            else (),
        )
    )
    return SentResponse(message=message_response(result.message, message_view))


@router.put("/{dialog_id}/avatar", response_model=GroupResponse)
async def set_avatar(
    dialog_id: UUID,
    body: SetAvatarRequest,
    actor: Actor,
    runtime: Runtime,
    idempotency_key: Annotated[UUID7, Header(alias="Idempotency-Key")],
) -> GroupResponse:
    await runtime.change_group_avatar(
        ChangeGroupAvatarCommand(
            dialog_id=dialog_id,
            actor_id=actor,
            command_id=idempotency_key,
            avatar_object_id=body.object_id,
        )
    )
    return await current_group(runtime, actor, dialog_id)


@router.delete("/{dialog_id}/avatar", response_model=GroupResponse)
async def remove_avatar(
    dialog_id: UUID,
    actor: Actor,
    runtime: Runtime,
    idempotency_key: Annotated[UUID7, Header(alias="Idempotency-Key")],
) -> GroupResponse:
    await runtime.remove_group_avatar(
        RemoveGroupAvatarCommand(
            dialog_id=dialog_id,
            actor_id=actor,
            command_id=idempotency_key,
        )
    )
    return await current_group(runtime, actor, dialog_id)


@router.post("/{dialog_id}/attachments/thumbnails")
async def thumbnail_tickets(
    dialog_id: UUID,
    items: Annotated[
        tuple[ThumbnailRequest, ...], Body(min_length=1, max_length=MAX_THUMBNAILS)
    ],
    actor: Actor,
    runtime: Runtime,
    response: Response,
) -> tuple[DownloadTicketResponse | ThumbnailError, ...]:
    response.headers["Cache-Control"] = "private, no-store"
    results = await runtime.get_thumbnail_tickets(
        GetThumbnailTicketsQuery(
            actor_id=actor,
            dialog_id=dialog_id,
            items=tuple((item.message_id, item.object_id) for item in items),
        )
    )
    return tuple(
        ThumbnailError(code=result)
        if isinstance(result, ThumbnailFailure)
        else DownloadTicketResponse(url=result.url, expires_at=result.expires_at)
        for result in results
    )


@router.get("/{dialog_id}/banner/download", response_model=DownloadTicketResponse)
async def banner_download(
    dialog_id: UUID,
    actor: Actor,
    runtime: Runtime,
    response: Response,
    object_id: Annotated[UUID, Query(alias="objectId")],
) -> DownloadTicketResponse:
    response.headers["Cache-Control"] = "private, no-store"
    ticket = await runtime.get_avatar_download(
        GetAvatarDownloadQuery(
            actor_id=actor, dialog_id=dialog_id, kind="banner", object_id=object_id
        )
    )
    return DownloadTicketResponse(url=ticket.url, expires_at=ticket.expires_at)


@router.get(
    "/{dialog_id}/{kind}/source/download", response_model=DownloadTicketResponse
)
async def group_source_download(
    dialog_id: UUID,
    kind: Literal["avatar", "banner"],
    actor: Actor,
    runtime: Runtime,
    response: Response,
) -> DownloadTicketResponse:
    response.headers["Cache-Control"] = "private, no-store"
    ticket = await runtime.get_avatar_download(
        GetAvatarDownloadQuery(
            actor_id=actor, dialog_id=dialog_id, kind=kind, source=True
        )
    )
    return DownloadTicketResponse(url=ticket.url, expires_at=ticket.expires_at)


@router.get("/{dialog_id}/avatar/download", response_model=DownloadTicketResponse)
async def avatar_download(
    dialog_id: UUID,
    actor: Actor,
    runtime: Runtime,
    response: Response,
) -> DownloadTicketResponse:
    response.headers["Cache-Control"] = "private, no-store"
    ticket = await runtime.get_avatar_download(
        GetAvatarDownloadQuery(actor_id=actor, dialog_id=dialog_id)
    )
    return DownloadTicketResponse(url=ticket.url, expires_at=ticket.expires_at)


@router.get(
    "/{dialog_id}/messages/{message_id}/attachments/{object_id}/download",
    response_model=DownloadTicketResponse,
)
async def attachment_download(
    dialog_id: UUID,
    message_id: UUID,
    object_id: UUID,
    actor: Actor,
    runtime: Runtime,
    response: Response,
    variant: MediaVariant = MediaVariant.ORIGINAL,
) -> DownloadTicketResponse:
    response.headers["Cache-Control"] = "private, no-store"
    ticket = await runtime.get_attachment_download(
        GetAttachmentDownloadQuery(
            actor_id=actor,
            dialog_id=dialog_id,
            message_id=message_id,
            object_id=object_id,
            variant=variant,
        )
    )
    return DownloadTicketResponse(url=ticket.url, expires_at=ticket.expires_at)


@router.post("/{dialog_id}/receipts", response_model=AdvanceReceiptResponse)
async def advance_receipt(
    dialog_id: UUID,
    body: AdvanceReceiptRequest,
    actor: Actor,
    runtime: Runtime,
    response: Response,
) -> AdvanceReceiptResponse:
    response.headers["Cache-Control"] = "private, no-store"
    result = await runtime.advance_receipt(
        AdvanceReceiptFacadeCommand(
            actor_id=actor,
            dialog_id=dialog_id,
            kind=body.kind,
            through_message_id=body.through_message_id,
        )
    )
    return AdvanceReceiptResponse(
        watermark=ReceiptWatermarkResponse.from_dto(result.watermark),
        changed=result.changed,
    )


@router.post("/{dialog_id}/link-previews/request")
async def link_preview(
    dialog_id: UUID,
    body: LinkPreviewRequest,
    actor: Actor,
    runtime: Runtime,
    response: Response,
) -> LinkPreview:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await runtime.get_link_preview(
            GetLinkPreviewQuery(
                actor_id=actor,
                dialog_id=dialog_id,
                message_id=body.message_id,
                version=body.version,
                ordinal=body.ordinal,
            )
        )
    except PreviewUnavailableError as error:
        raise HTTPException(503, "preview unavailable") from error


@router.get("/{dialog_id}/shared", response_model=SharedResponse)
async def shared_content(
    dialog_id: UUID,
    actor: Actor,
    runtime: Runtime,
    response: Response,
    kind: Annotated[SharedKind, Query(alias="type")],
    cursor: Cursor = None,
    limit: Limit = 30,
) -> SharedResponse:
    response.headers["Cache-Control"] = "private, no-store"
    scope = f"shared:v1:{dialog_id}:{kind.value}:desc"
    decoded = runtime.cursors.decode(cursor, actor, scope) if cursor else None
    page = await runtime.get_shared_content(
        GetSharedContentQuery(
            actor_id=actor,
            dialog_id=dialog_id,
            kind=kind,
            limit=limit,
            start=decoded.after if decoded else None,
            ordinal=decoded.ordinal if decoded else 0,
            through=decoded.through if decoded else None,
        )
    )
    return SharedResponse(
        items=tuple(
            SharedItemResponse.model_validate(item, from_attributes=True)
            for item in page.items
        ),
        next_cursor=runtime.cursors.encode(
            actor,
            scope,
            after=page.resume_position,
            through=page.through,
            ordinal=page.resume_ordinal,
        )
        if page.resume_position
        else None,
    )


@router.get("/{dialog_id}/messages", response_model=HistoryResponse)
async def history(
    dialog_id: UUID,
    actor: Actor,
    runtime: Runtime,
    response: Response,
    cursor: Cursor = None,
    limit: Limit = 50,
    message_view: MessageView = "v1",
    receipt_view: ReceiptView = None,
) -> HistoryResponse:
    response.headers["Cache-Control"] = "private, no-store"
    scope = f"history:{dialog_id}:position:asc"
    decoded = runtime.cursors.decode(cursor, actor, scope) if cursor else None
    page = await runtime.get_message_history(
        GetMessageHistoryQuery(
            actor_id=actor,
            dialog_id=dialog_id,
            after=decoded.after if decoded else 0,
            through=decoded.through if decoded else None,
            limit=limit,
            include_receipts=receipt_view is not None,
        )
    )
    after = page.items[-1].position if page.items else (decoded.after if decoded else 0)
    return HistoryResponse(
        items=tuple(
            message_response(item, message_view, status)
            for item, status in zip(
                page.items,
                page.delivery_statuses or (None,) * len(page.items),
                strict=True,
            )
        ),
        next_cursor=runtime.cursors.encode(
            actor, scope, after=after, through=page.through
        )
        if after < page.through
        else None,
    )


@router.patch(
    "/{dialog_id}/messages/{message_id}", response_model=MessageSnapshotResponse
)
async def edit_message(
    dialog_id: UUID,
    message_id: UUID,
    body: EditTextRequest,
    actor: Actor,
    runtime: Runtime,
    response: Response,
    idempotency_key: Annotated[UUID7, Header()],
    if_match: Annotated[str, Header(pattern=r'^"[1-9][0-9]{0,18}"$')],
) -> MessageSnapshotResponse:
    response.headers["Cache-Control"] = "private, no-store"
    edited = await runtime.edit_message(
        EditMessageTextCommand(
            dialog_id=dialog_id,
            actor_id=actor,
            message_id=message_id,
            new_text=body.text,
            command_id=idempotency_key,
            expected_version=int(if_match[1:-1]),
        )
    )
    return message_response(edited.message, "tombstones-v1")


@router.delete("/{dialog_id}/messages/{message_id}", response_model=TombstoneResponse)
async def delete_message(
    dialog_id: UUID,
    message_id: UUID,
    actor: Actor,
    runtime: Runtime,
    response: Response,
    idempotency_key: Annotated[UUID7, Header()],
) -> TombstoneResponse:
    response.headers["Cache-Control"] = "private, no-store"
    deleted = await runtime.delete_message(
        DeleteMessageCommand(
            dialog_id=dialog_id,
            message_id=message_id,
            actor_id=actor,
            command_id=idempotency_key,
        )
    )
    return TombstoneResponse.from_dto(deleted)


@router.get(
    "/{dialog_id}/messages/{message_id}", response_model=MessageSnapshotResponse
)
async def message(
    dialog_id: UUID,
    message_id: UUID,
    actor: Actor,
    runtime: Runtime,
    response: Response,
    message_view: MessageView = "v1",
) -> MessageSnapshotResponse:
    response.headers["Cache-Control"] = "private, no-store"
    return message_response(
        await runtime.get_message_by_id(
            GetMessageByIdQuery(
                actor_id=actor, dialog_id=dialog_id, message_id=message_id
            )
        ),
        message_view,
    )


@router.get(
    "/{dialog_id}/messages/{message_id}/readers", response_model=MessageReadersResponse
)
async def message_readers(
    dialog_id: UUID,
    message_id: UUID,
    actor: Actor,
    runtime: Runtime,
    response: Response,
    cursor: Cursor = None,
    limit: Limit = 50,
) -> MessageReadersResponse:
    response.headers["Cache-Control"] = "private, no-store"
    scope = f"readers:{dialog_id}:{message_id}:reader-id:asc"
    decoded = runtime.cursors.decode(cursor, actor, scope) if cursor else None
    page = await runtime.get_message_readers(
        GetMessageReadersQuery(
            actor_id=actor,
            dialog_id=dialog_id,
            message_id=message_id,
            after=UUID(int=decoded.after) if decoded else None,
            limit=limit,
        )
    )
    return MessageReadersResponse(
        items=tuple(
            MessageReaderResponse(
                reader_id=item.reader_id, status_version=item.status_version
            )
            for item in page.items
        ),
        next_cursor=runtime.cursors.encode(
            actor, scope, after=page.next_after.int, through=None
        )
        if page.next_after is not None
        else None,
    )
