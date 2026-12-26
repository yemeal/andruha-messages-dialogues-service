"""Собирает прикладные сценарии Messages с адаптерами Cassandra."""

import asyncio
import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from uuid import UUID, uuid7

import httpx2
import structlog
from cassandra.cluster import Session
from cqltrack.config import Config
from pydantic import BaseModel

from app.application.commands.dialogues.advance_direct_receipt.handler import (
    AdvanceDirectReceiptHandler,
)
from app.application.commands.dialogues.create_direct.handler import (
    CreateDirectDialogHandler,
)
from app.application.commands.dialogues.create_saved.handler import (
    CreateSavedDialogHandler,
)
from app.application.commands.dialogues.send_direct_message.handler import (
    SendDirectMessageHandler,
)
from app.application.commands.dialogues.send_saved_message.handler import (
    SendSavedMessageHandler,
)
from app.application.commands.groups.add_member.handler import AddGroupMemberHandler
from app.application.commands.groups.advance_receipt.handler import (
    AdvanceGroupReceiptHandler,
)
from app.application.commands.groups.change_avatar.handler import (
    ChangeGroupAvatarHandler,
)
from app.application.commands.groups.create_group.handler import (
    CreateGroupDialogHandler,
)
from app.application.commands.groups.edit_message.handler import EditMessageTextHandler
from app.application.commands.groups.leave_group.handler import LeaveGroupHandler
from app.application.commands.groups.remove_avatar.handler import (
    RemoveGroupAvatarHandler,
)
from app.application.commands.groups.remove_member.handler import (
    RemoveGroupMemberHandler,
)
from app.application.commands.groups.rename import RenameGroupDialogHandler
from app.application.commands.groups.send_message.handler import SendGroupMessageHandler
from app.application.commands.groups.transfer_ownership import (
    TransferGroupOwnershipHandler,
)
from app.application.commands.messaging.advance_receipt_facade import (
    AdvanceReceiptFacadeHandler,
)
from app.application.commands.messaging.delete_message.handler import (
    DeleteMessageHandler,
)
from app.application.commands.messaging.send_message_facade import (
    SendMessageFacadeHandler,
)
from app.application.events.origin import CommandOrigin
from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.ports.identity.member_profiles import MemberProfilesProtocol
from app.application.ports.identity.registered_users import RegisteredUsersProtocol
from app.application.ports.objects.attachments import (
    AttachmentReleaseProtocol,
    AttachmentsUnavailableError,
    AttachmentVerifierProtocol,
    MediaDownload,
    MediaPurpose,
    MediaVariant,
)
from app.application.ports.queries.link_previews import LinkPreviews
from app.application.queries.dialogues.get_attachment_download.handler import (
    GetAttachmentDownloadHandler,
)
from app.application.queries.dialogues.get_dialog_by_id.handler import (
    GetDialogByIdHandler,
)
from app.application.queries.dialogues.get_dialog_kind.handler import (
    GetDialogKindHandler,
)
from app.application.queries.dialogues.get_dialog_list.handler import (
    GetDialogListHandler,
)
from app.application.queries.dialogues.get_link_preview.handler import (
    GetLinkPreviewHandler,
)
from app.application.queries.dialogues.get_message_by_id.handler import (
    GetMessageByIdHandler,
)
from app.application.queries.dialogues.get_message_history.handler import (
    GetMessageHistoryHandler,
)
from app.application.queries.dialogues.get_message_readers.handler import (
    GetMessageReadersHandler,
)
from app.application.queries.dialogues.get_shared_content.handler import (
    GetSharedContentHandler,
)
from app.application.queries.dialogues.get_sync_events.handler import (
    GetSyncEventsHandler,
)
from app.application.queries.dialogues.get_thumbnail_tickets.handler import (
    GetThumbnailTicketsHandler,
)
from app.application.queries.groups.get_avatar_download.handler import (
    GetAvatarDownloadHandler,
)
from app.application.queries.groups.get_group_by_id.handler import GetGroupByIdHandler
from app.core.jwt import JWTSettings
from app.core.messaging import MessagingSettings
from app.domain.clock import utc_now
from app.domain.value_objects.object_id import ObjectId
from app.infrastructure.identity.member_profiles import HTTPMemberProfiles
from app.infrastructure.identity.registered_users import HTTPRegisteredUsers
from app.infrastructure.link_previews import preview_connection
from app.infrastructure.object_storage import (
    HTTPObjectStorage,
    object_storage_connection,
)
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.driver.connection import (
    cassandra_connection,
)
from app.infrastructure.persistence.cassandra.limits import MAX_IDLE_REPAIR_SECONDS
from app.infrastructure.persistence.cassandra.repositories.dialogues import (
    CassandraDirectDialogs,
    CassandraSavedDialogs,
)
from app.infrastructure.persistence.cassandra.repositories.messages import (
    CassandraGroupSends,
    CassandraMessages,
)
from app.infrastructure.persistence.cassandra.repositories.receipt_watermarks import (
    CassandraReceiptWatermarks,
)
from app.infrastructure.security.access_tokens import AccessTokenVerifier
from app.infrastructure.security.cursors import CursorCodec

logger = structlog.get_logger()
REQUIRED_TABLES = frozenset(
    {
        "canonical_rows",
        "dialog_creations",
        "message_sends",
        "work_rows",
        "message_history",
        "message_lookup",
        "user_projection_state",
        "user_projection_results",
        "user_sync",
        "user_dialogs",
        "user_dialog_bucket_links",
        "group_command_archive",
        "message_outbox",
    }
)


class AttachmentsDisabledError(AttachmentsUnavailableError):
    """В текущем режиме Messages принимает только текст."""


class TextOnlyAttachments:
    async def require_ready(
        self,
        sender_id: UUID,
        attachments: tuple[ObjectId, ...],
        *,
        client_message_id: UUID | None = None,
    ) -> None:
        raise AttachmentsDisabledError()

    async def create_download(
        self,
        object_id: UUID,
        purpose: MediaPurpose,
        variant: MediaVariant = MediaVariant.ORIGINAL,
    ) -> MediaDownload:
        raise AttachmentsDisabledError()


class _Table(BaseModel):
    table_name: str


class MessageWrites:
    """Подключает одни сценарии отправки и подтверждений к HTTP и Kafka."""

    def __init__(
        self,
        session: Session | AsyncCassandraSession,
        *,
        origin: CommandOrigin | None = None,
        receipt_writes_enabled: bool = True,
        group_lifecycle_events_enabled: bool = False,
        attachments: AttachmentVerifierProtocol | None = None,
        releases: AttachmentReleaseProtocol | None = None,
    ) -> None:
        self.session = (
            session
            if isinstance(session, AsyncCassandraSession)
            else AsyncCassandraSession(session)
        )
        self.direct = CassandraDirectDialogs(self.session)
        self.saved = CassandraSavedDialogs(self.session)
        self.messages = CassandraMessages(
            self.session,
            releases=releases,
            origin=origin,
            group_lifecycle_events_enabled=group_lifecycle_events_enabled,
        )
        self.views = self.messages.views
        self.attachments: AttachmentVerifierProtocol = (
            attachments or TextOnlyAttachments()
        )
        self.groups = self.views.groups
        self.send_direct = SendDirectMessageHandler(
            self.direct, self.messages, self.attachments, utc_now, uuid7
        )
        self.send_saved = SendSavedMessageHandler(
            self.saved, self.messages, self.attachments, utc_now, uuid7
        )
        self.send_group = SendGroupMessageHandler(
            CassandraGroupSends(self.messages), utc_now, uuid7, self.attachments
        )
        self.send_message = SendMessageFacadeHandler(
            self.groups, self.send_direct, self.send_group, self.send_saved
        )
        self.get_dialog_kind = GetDialogKindHandler(
            self.direct, self.saved, self.groups
        )
        self.advance_receipt = AdvanceReceiptFacadeHandler(
            self.groups,
            AdvanceDirectReceiptHandler(
                self.direct,
                self.messages,
                self.messages.direct_receipts,
                utc_now,
                uuid7,
                complete_projection=self.messages.direct_receipts.complete_projection,
            ),
            AdvanceGroupReceiptHandler(self.messages.group_receipts, utc_now, uuid7),
            dialog_access=self.get_dialog_kind,
            enabled=receipt_writes_enabled,
        )

    async def validate_schema(self, *, require_command_origin: bool = False) -> None:
        page = await self.session.execute(
            "SELECT table_name FROM system_schema.tables WHERE keyspace_name=%s",
            (self.session.keyspace,),
        )
        tables = {
            _Table.model_validate(row, from_attributes=True).table_name
            for row in page.current_rows
        }
        if not tables >= REQUIRED_TABLES:
            raise StorageUnavailableError("Messages migrations are required")
        await self.views.shared.validate_schema(tables)
        columns = (
            "acceptance, command_origin" if require_command_origin else "acceptance"
        )
        await self.session.execute(
            f"SELECT {columns} FROM message_sends WHERE sender_id=%s AND client_message_id=%s",
            (uuid7(), uuid7()),
        )


class MessagingRuntime(MessageWrites):
    def __init__(
        self,
        session: Session | AsyncCassandraSession,
        identity: RegisteredUsersProtocol,
        verifier: AccessTokenVerifier,
        cursors: CursorCodec,
        profiles: MemberProfilesProtocol | None = None,
        *,
        message_delete_enabled: bool = True,
        receipt_writes_enabled: bool = True,
        group_lifecycle_events_enabled: bool = False,
        object_storage: HTTPObjectStorage | None = None,
        previews: LinkPreviews | None = None,
    ) -> None:
        super().__init__(
            session,
            receipt_writes_enabled=receipt_writes_enabled,
            group_lifecycle_events_enabled=group_lifecycle_events_enabled,
            attachments=object_storage,
            releases=object_storage,
        )
        self._receipt_writes_enabled = receipt_writes_enabled
        self.verifier = verifier
        self.cursors = cursors
        self.create_direct = CreateDirectDialogHandler(
            self.direct, self.views, identity, utc_now, uuid7
        )
        self.create_saved = CreateSavedDialogHandler(
            self.saved, self.views, identity, utc_now, uuid7
        )
        self.edit_message = EditMessageTextHandler(self.messages.changes, utc_now)
        self.delete_message = DeleteMessageHandler(
            self.messages.changes, utc_now, enabled=message_delete_enabled
        )
        avatars = (
            object_storage.avatars()
            if object_storage is not None
            else TextOnlyAttachments()
        )
        self.rename_group = RenameGroupDialogHandler(
            self.groups, utc_now, avatars=avatars, banners=object_storage
        )
        self.change_group_avatar = ChangeGroupAvatarHandler(
            self.groups, avatars, utc_now
        )
        self.remove_group_avatar = RemoveGroupAvatarHandler(self.groups, utc_now)
        self.transfer_ownership = TransferGroupOwnershipHandler(self.groups, utc_now)
        self.leave_group = LeaveGroupHandler(
            self.groups, utc_now, notifications=self.views
        )
        self.remove_group_member = RemoveGroupMemberHandler(
            self.groups, utc_now, notifications=self.views
        )
        self.add_group_member = AddGroupMemberHandler(
            self.groups, identity, utc_now, projections=self.views
        )
        self.create_group = CreateGroupDialogHandler(
            self.groups,
            self.views,
            identity,
            avatars,
            utc_now,
            complete_projection=self.groups.complete_creation_projection,
        )
        self.get_dialog_by_id = GetDialogByIdHandler(
            self.get_dialog_kind, self.views, profiles
        )
        self.get_group_by_id = GetGroupByIdHandler(self.groups)
        self.get_message_by_id = GetMessageByIdHandler(
            self.get_dialog_kind, self.messages
        )
        self.get_link_preview = GetLinkPreviewHandler(self.get_message_by_id, previews)
        media_downloads = (
            object_storage if object_storage is not None else TextOnlyAttachments()
        )
        self.get_attachment_download = GetAttachmentDownloadHandler(
            self.get_message_by_id, media_downloads
        )
        self.get_thumbnail_tickets = GetThumbnailTicketsHandler(
            self.get_attachment_download
        )
        self.get_avatar_download = GetAvatarDownloadHandler(
            self.get_group_by_id, media_downloads
        )
        receipt_reads = CassandraReceiptWatermarks(self.session)
        self.get_message_readers = GetMessageReadersHandler(
            self.get_dialog_kind, self.messages, receipt_reads
        )
        self.get_message_history = GetMessageHistoryHandler(
            self.get_dialog_kind, self.messages, receipt_reads
        )
        self.get_dialog_list = GetDialogListHandler(self.views)
        self.get_shared_content = GetSharedContentHandler(
            self.get_dialog_kind, self.views.shared
        )
        self.get_sync_events = GetSyncEventsHandler(self.views)

    async def ready(self) -> bool:
        try:
            await self.validate_schema()
            return True
        except Exception:
            return False

    async def repair_loop(self, interval: float) -> None:
        delay = interval
        while True:
            try:
                repaired = await self.messages.repair_pending(
                    limit=32, recover_receipts=self._receipt_writes_enabled
                )
            except StorageUnavailableError:
                repaired = 0
                logger.warning("message recovery unavailable")
            delay = (
                interval
                if repaired
                else min(delay * 2, max(interval, MAX_IDLE_REPAIR_SECONDS))
            )
            await asyncio.sleep(random.uniform(delay * 0.75, delay))


@asynccontextmanager
async def messaging_runtime(
    settings: MessagingSettings,
) -> AsyncIterator[MessagingRuntime]:
    if settings.cursor_key_file is None:
        raise ValueError("MESSAGING_CURSOR_KEY_FILE is required for the business role")
    cursors = CursorCodec(settings.cursor_key_file.read_bytes())
    verifier = AccessTokenVerifier(JWTSettings())
    credential = settings.identity_service_token.get_secret_value()
    if not credential.strip():
        raise ValueError("MESSAGING_IDENTITY_SERVICE_TOKEN is required")
    config = Config.load(str(settings.cassandra_config))
    async with (
        cassandra_connection(config) as session,
        httpx2.AsyncClient(
            base_url=settings.identity_url, timeout=3, trust_env=False
        ) as client,
        httpx2.AsyncClient(
            base_url=settings.profile_url, timeout=2, trust_env=False
        ) as profile_client,
        object_storage_connection(settings) as object_storage,
        preview_connection(settings) as previews,
    ):
        runtime = MessagingRuntime(
            session,
            HTTPRegisteredUsers(client, service_token=credential),
            verifier,
            cursors,
            HTTPMemberProfiles(profile_client),
            message_delete_enabled=settings.message_delete_enabled,
            receipt_writes_enabled=settings.receipt_writes_enabled,
            group_lifecycle_events_enabled=settings.group_lifecycle_events_enabled,
            object_storage=object_storage,
            previews=previews,
        )
        await runtime.validate_schema()
        task = asyncio.create_task(
            runtime.repair_loop(settings.repair_interval_seconds)
        )
        try:
            yield runtime
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
