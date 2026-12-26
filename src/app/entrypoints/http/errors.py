from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.application.exceptions.dependencies import (
    IdentityUnavailableError,
    ProjectionUnavailableError,
    StorageUnavailableError,
)
from app.application.exceptions.dialogues import (
    DialogProjectionsIncompleteError,
    ReceiptsNotSupportedError,
    UserNotRegisteredError,
)
from app.application.exceptions.groups import (
    ConcurrentModificationError,
    DialogNotFoundError,
    GroupCreationConflictError,
    GroupMembershipConflictError,
    GroupMetadataConflictError,
    GroupOwnershipConflictError,
    MessageEditConflictError,
    MessageNotFoundError,
    MessageSendConflictError,
    MessageVersionConflictError,
)
from app.application.ports.objects.attachments import (
    AttachmentsUnavailableError,
    ObjectNotUsableError,
    VariantPendingError,
    VariantUnavailableError,
)
from app.domain.exceptions.base import DomainError
from app.domain.exceptions.dialogues import NotDialogParticipantError
from app.domain.exceptions.groups import CannotRemoveOwnerError, NotGroupOwnerError
from app.domain.exceptions.messages import (
    MessageDeletedError,
    MessageDeletionForbiddenError,
    NotMessageAuthorError,
)
from app.domain.exceptions.receipts import NotIncomingMessageError
from app.infrastructure.bootstrap.messaging import AttachmentsDisabledError
from app.infrastructure.security.cursors import ExpiredCursorError, InvalidCursorError


def install_errors(app: FastAPI) -> None:
    async def map_error(request: Request, error: Exception) -> JSONResponse:
        code, detail, status = "invalid_request", "invalid request", 422
        if isinstance(
            error,
            (
                StorageUnavailableError,
                ConcurrentModificationError,
                IdentityUnavailableError,
                ProjectionUnavailableError,
                DialogProjectionsIncompleteError,
            ),
        ):
            code, detail, status = (
                "temporarily_unavailable",
                "retry the same operation",
                503,
            )
        elif isinstance(
            error,
            (DialogNotFoundError, MessageNotFoundError, NotDialogParticipantError),
        ):
            code, detail, status = "not_found", "resource not found", 404
        elif isinstance(error, GroupCreationConflictError):
            code, detail, status = (
                "group_create_conflict",
                "creation key already used",
                409,
            )
        elif isinstance(error, CannotRemoveOwnerError):
            code, detail, status = (
                "owner_protected",
                "group owner cannot be removed",
                409,
            )
        elif isinstance(error, NotGroupOwnerError):
            code, detail, status = (
                "group_owner_required",
                "only the owner can edit",
                403,
            )
        elif isinstance(
            error, (GroupMetadataConflictError, GroupOwnershipConflictError)
        ):
            code, detail, status = (
                "group_command_conflict",
                "command key already used",
                409,
            )
        elif isinstance(error, GroupMembershipConflictError):
            code, detail, status = (
                "membership_conflict",
                "membership key already used",
                409,
            )
        elif isinstance(error, MessageSendConflictError):
            code, detail, status = "send_conflict", "send identity already used", 409
        elif isinstance(error, MessageEditConflictError):
            code, detail, status = (
                "message_command_conflict",
                "command key already used",
                409,
            )
        elif isinstance(error, MessageVersionConflictError):
            code, detail, status = (
                "message_version_conflict",
                "message version changed",
                412,
            )
        elif isinstance(error, NotMessageAuthorError):
            code, detail, status = (
                "message_edit_forbidden",
                "only the author can edit",
                403,
            )
        elif isinstance(error, MessageDeletionForbiddenError):
            code, detail, status = (
                "message_delete_forbidden",
                "only the author or current group owner can delete",
                403,
            )
        elif isinstance(error, MessageDeletedError):
            code, detail, status = "message_deleted", "message has been deleted", 409
        elif isinstance(error, ReceiptsNotSupportedError):
            code, detail, status = (
                "receipts_not_supported",
                "receipts are unavailable for this dialog",
                403,
            )
        elif isinstance(error, NotIncomingMessageError):
            code, detail, status = (
                "receipt_requires_incoming_message",
                "only incoming messages can be acknowledged",
                403,
            )
        elif isinstance(error, UserNotRegisteredError):
            code, detail, status = (
                "user_not_registered",
                "registration is not completed",
                409,
            )
        elif isinstance(error, ExpiredCursorError):
            code, detail, status = (
                "full_resync_required",
                "cursor expired; request a new snapshot",
                410,
            )
        elif isinstance(error, InvalidCursorError):
            code, detail, status = "invalid_cursor", "invalid cursor", 400
        elif isinstance(error, VariantPendingError):
            code, detail, status = "variant_pending", "media is being prepared", 409
        elif isinstance(error, VariantUnavailableError):
            code, detail, status = "variant_unavailable", "media is unavailable", 422
        elif isinstance(error, AttachmentsDisabledError):
            code, detail, status = "media_not_available", "media is not enabled", 503
        elif isinstance(error, AttachmentsUnavailableError):
            code, detail, status = (
                "attachment_validation_unavailable",
                "retry the same operation",
                503,
            )
        elif isinstance(error, ObjectNotUsableError):
            code, detail, status = (
                "attachment_not_usable",
                "object is unavailable for this use",
                422,
            )
        content = {"code": code, "detail": detail}
        if isinstance(error, DialogProjectionsIncompleteError):
            content["dialogId"] = str(error.dialog_id)
        return JSONResponse(
            content,
            status_code=status,
            headers={
                "Cache-Control": "no-store",
                **(
                    {"Retry-After": "1"}
                    if status == 503 or isinstance(error, VariantPendingError)
                    else {}
                ),
            },
        )

    for error_type in (
        ConcurrentModificationError,
        GroupMembershipConflictError,
        GroupMetadataConflictError,
        GroupOwnershipConflictError,
        StorageUnavailableError,
        IdentityUnavailableError,
        ProjectionUnavailableError,
        DialogProjectionsIncompleteError,
        DialogNotFoundError,
        GroupCreationConflictError,
        MessageNotFoundError,
        MessageSendConflictError,
        MessageEditConflictError,
        MessageVersionConflictError,
        ReceiptsNotSupportedError,
        UserNotRegisteredError,
        DomainError,
        InvalidCursorError,
        AttachmentsUnavailableError,
        ObjectNotUsableError,
        VariantPendingError,
        VariantUnavailableError,
        RequestValidationError,
    ):
        app.add_exception_handler(error_type, map_error)
