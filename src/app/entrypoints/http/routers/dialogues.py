"""Versioned text messaging API; the actor always comes from the verified JWT."""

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
from pydantic import UUID7, BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.application.commands.dialogues.create_direct.command import (
    CreateDirectDialogCommand,
)
from app.application.commands.dialogues.create_saved.command import (
    CreateSavedDialogCommand,
)
from app.application.commands.dialogues.send_direct_message.command import (
    SendDirectMessageCommand,
)
from app.application.commands.dialogues.send_saved_message.command import (
    SendSavedMessageCommand,
)
from app.application.commands.groups.add_member.command import AddGroupMemberCommand
from app.application.commands.groups.create_group.command import (
    CreateGroupDialogCommand,
)
from app.application.commands.groups.edit_message.command import EditMessageTextCommand
from app.application.commands.groups.leave_group.command import LeaveGroupCommand
from app.application.commands.groups.remove_member.command import (
    RemoveGroupMemberCommand,
)
from app.application.commands.groups.rename import RenameGroupDialogCommand
from app.application.commands.groups.send_message.command import SendGroupMessageCommand
from app.application.commands.groups.transfer_ownership import (
    TransferGroupOwnershipCommand,
)
from app.application.commands.messaging.delete_message.command import (
    DeleteMessageCommand,
)
from app.application.dto.groups import GroupDialogDTO
from app.application.dto.messages import (
    MessageDTO,
    MessageSnapshotDTO,
    MessageTombstoneDTO,
)
from app.application.dto.reading import DialogSummary
from app.application.ports.persistence.repositories.dialog_lookup import DialogKind
from app.application.queries.dialogues.get_dialog_by_id.query import GetDialogByIdQuery
from app.application.queries.dialogues.get_dialog_kind.query import GetDialogKindQuery
from app.application.queries.dialogues.get_dialog_list.query import GetDialogListQuery
from app.application.queries.dialogues.get_message_by_id.query import (
    GetMessageByIdQuery,
)
from app.application.queries.dialogues.get_message_history.query import (
    GetMessageHistoryQuery,
)
from app.application.queries.dialogues.get_sync_events.query import GetSyncEventsQuery
from app.application.queries.groups.get_group_by_id.query import GetGroupByIdQuery
from app.domain.limits import (
    MAX_GROUP_MEMBERS,
    MAX_GROUP_TITLE_LENGTH,
    MAX_MESSAGE_TEXT_LENGTH,
)
from app.infrastructure.bootstrap.messaging import MessagingRuntime
from app.infrastructure.persistence.cassandra.limits import MAX_PAGE_SIZE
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
    title: str = Field(min_length=1, max_length=MAX_GROUP_TITLE_LENGTH)


class TransferOwnershipRequest(HTTPModel):
    new_owner_id: UUID


class GroupResponse(HTTPModel):
    dialog_id: UUID
    kind: Literal["GROUP"]
    title: str
    owner_id: UUID
    participant_ids: tuple[UUID, ...]
    version: int
    avatar_object_id: UUID | None
    created_at: datetime

    @classmethod
    def from_dto(cls, group: GroupDialogDTO) -> Self:
        return cls(
            dialog_id=group.id,
            kind="GROUP",
            title=group.title,
            owner_id=group.owner_id,
            participant_ids=group.members,
            version=group.version,
            avatar_object_id=group.avatar_object_id,
            created_at=group.created_at,
        )


class SendTextRequest(HTTPModel):
    client_message_id: UUID
    text: str = Field(min_length=1, max_length=MAX_MESSAGE_TEXT_LENGTH)


class EditTextRequest(HTTPModel):
    text: str | None = Field(max_length=MAX_MESSAGE_TEXT_LENGTH)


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

    @classmethod
    def from_dto(cls, message: MessageDTO) -> Self:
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


def message_response(message: MessageSnapshotDTO) -> MessageSnapshotResponse:
    if isinstance(message, MessageTombstoneDTO):
        return TombstoneResponse.from_dto(message)
    return MessageResponse.from_dto(message)


class DialogResponse(HTTPModel):
    dialog_id: UUID
    kind: str
    participant_ids: tuple[UUID, ...]
    created_at: datetime
    last_position: int
    last_message: MessageSnapshotResponse | None = Field(default=None)

    @classmethod
    def from_dto(cls, dialog: DialogSummary) -> Self:
        return cls(
            dialog_id=dialog.id,
            kind=dialog.kind,
            participant_ids=dialog.participant_ids,
            created_at=dialog.created_at,
            last_position=dialog.last_position,
            last_message=message_response(dialog.last_message)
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


class DialogsResponse(HTTPModel):
    items: tuple[GroupCardResponse | DialogResponse, ...]
    next_cursor: str | None


class SyncResponseEntry(HTTPModel):
    sequence: int
    event_id: UUID
    type: str
    dialog_id: UUID
    message: MessageSnapshotResponse | None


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
    return GroupResponse.from_dto(group)


@router.post("/direct", response_model=CreatedResponse)
async def create_direct(
    body: CreateDirectRequest, actor: Actor, runtime: Runtime, response: Response
) -> CreatedResponse:
    result = await runtime.create_direct(
        CreateDirectDialogCommand(actor_id=actor, peer_id=body.peer_id)
    )
    response.status_code = 201 if result.created else 200
    dialog = await runtime.get_dialog_by_id(
        GetDialogByIdQuery(actor_id=actor, dialog_id=result.dialog.id)
    )
    return CreatedResponse(
        dialog=DialogResponse.from_dto(dialog), created=result.created
    )


@router.post("/saved", response_model=CreatedResponse)
async def create_saved(
    actor: Actor, runtime: Runtime, response: Response
) -> CreatedResponse:
    result = await runtime.create_saved(CreateSavedDialogCommand(actor_id=actor))
    response.status_code = 201 if result.created else 200
    dialog = await runtime.get_dialog_by_id(
        GetDialogByIdQuery(actor_id=actor, dialog_id=result.dialog.id)
    )
    return CreatedResponse(
        dialog=DialogResponse.from_dto(dialog), created=result.created
    )


@router.get("/sync", response_model=SyncResponse)
async def sync(
    actor: Actor,
    runtime: Runtime,
    response: Response,
    cursor: Cursor = None,
    limit: Limit = 50,
    view: View = "v1",
) -> SyncResponse:
    response.headers["Cache-Control"] = "no-store"
    scope = "sync:sequence:asc" if view == "v1" else "sync:sequence:asc:groups-v1"
    decoded = runtime.cursors.decode(cursor, actor, scope) if cursor else None
    batch = await runtime.get_sync_events(
        GetSyncEventsQuery(
            actor_id=actor,
            after=decoded.after if decoded else 0,
            through=decoded.through if decoded else None,
            limit=limit,
            include_groups=view == "groups-v1",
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
                message=message_response(item.message) if item.message else None,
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
        card = DialogResponse.from_dto(item)
        if item.group is not None:
            items.append(
                GroupCardResponse(
                    **card.model_dump(), group=GroupResponse.from_dto(item.group)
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
) -> DialogResponse:
    response.headers["Cache-Control"] = "private, no-store"
    value = await runtime.get_dialog_by_id(
        GetDialogByIdQuery(actor_id=actor, dialog_id=dialog_id)
    )
    card = DialogResponse.from_dto(value)
    if view == "groups-v1" and value.group is not None:
        group = GroupResponse.from_dto(value.group)
        profiles = (
            await runtime.profiles.read(group.participant_ids, authorization)
            if runtime.profiles and authorization
            else ()
        )
        # Profile IO may overlap a removal. Resolve access again before returning.
        if runtime.profiles and authorization:
            group = await current_group(runtime, actor, dialog_id)
        return GroupDetailResponse(
            **(card.model_dump() | {"participant_ids": group.participant_ids}),
            group=group,
            profiles=tuple(
                MemberProfileResponse.model_validate(profile, from_attributes=True)
                for profile in profiles
                if profile.user_id in group.participant_ids
            ),
        )
    return card


@router.post("/{dialog_id}/messages", response_model=SentResponse)
async def send(
    dialog_id: UUID,
    body: SendTextRequest,
    actor: Actor,
    runtime: Runtime,
    response: Response,
) -> SentResponse:
    response.headers["Cache-Control"] = "private, no-store"
    kind = await runtime.get_dialog_kind(
        GetDialogKindQuery(actor_id=actor, dialog_id=dialog_id)
    )
    if kind is DialogKind.DIRECT:
        result = await runtime.send_direct(
            SendDirectMessageCommand(
                dialog_id=dialog_id,
                actor_id=actor,
                client_message_id=body.client_message_id,
                text=body.text,
            )
        )
    elif kind is DialogKind.GROUP:
        result = await runtime.send_group(
            SendGroupMessageCommand(
                dialog_id=dialog_id,
                actor_id=actor,
                client_message_id=body.client_message_id,
                text=body.text,
            )
        )
    else:
        result = await runtime.send_saved(
            SendSavedMessageCommand(
                dialog_id=dialog_id,
                actor_id=actor,
                client_message_id=body.client_message_id,
                text=body.text,
            )
        )
    return SentResponse(message=message_response(result.message))


@router.get("/{dialog_id}/messages", response_model=HistoryResponse)
async def history(
    dialog_id: UUID,
    actor: Actor,
    runtime: Runtime,
    response: Response,
    cursor: Cursor = None,
    limit: Limit = 50,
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
        )
    )
    after = page.items[-1].position if page.items else (decoded.after if decoded else 0)
    return HistoryResponse(
        items=tuple(message_response(item) for item in page.items),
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
    return message_response(edited.message)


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
) -> MessageSnapshotResponse:
    response.headers["Cache-Control"] = "private, no-store"
    return message_response(
        await runtime.get_message_by_id(
            GetMessageByIdQuery(
                actor_id=actor, dialog_id=dialog_id, message_id=message_id
            )
        )
    )
