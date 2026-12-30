import logging
import uuid
from pathlib import Path

from celery import shared_task
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.utils import timezone

from documents import matching
from documents.data_models import ConsumableDocument
from documents.data_models import DocumentMetadataOverrides
from documents.mail import EmailAttachment
from documents.mail import send_email
from documents.models import Correspondent
from documents.models import CustomField
from documents.models import CustomFieldInstance
from documents.models import Document
from documents.models import DocumentType
from documents.models import WorkflowAction
from documents.models import WorkflowTrigger
from documents.plugins.base import StopConsumeTaskError
from documents.signals import document_consumption_finished
from documents.templating.workflows import parse_w_workflow_placeholders
from documents.workflows.webhooks import send_webhook

logger = logging.getLogger("paperless.workflows.actions")

# Outlives the delay by far, so a task that Redis redelivers late still finds its token.
_DELAYED_WEBHOOK_TOKEN_SECONDS = 24 * 60 * 60


def build_workflow_action_context(
    document: Document | ConsumableDocument,
    overrides: DocumentMetadataOverrides | None,
) -> dict:
    """
    Build context dictionary for workflow action placeholder parsing.
    """
    use_overrides = overrides is not None

    if not use_overrides:
        return {
            "title": document.title,
            "doc_url": f"{settings.PAPERLESS_URL}{settings.BASE_URL}documents/{document.pk}/",
            "correspondent": document.correspondent.name
            if document.correspondent
            else "",
            "document_type": document.document_type.name
            if document.document_type
            else "",
            "owner_username": document.owner.username if document.owner else "",
            "filename": document.original_filename or "",
            "current_filename": document.filename or "",
            "added": timezone.localtime(document.added),
            "created": document.created,
            "id": document.pk,
            "custom_fields": CustomFieldInstance.global_objects.filter(
                document=document,
            ).select_related("field"),
        }

    correspondent_obj = (
        Correspondent.objects.filter(pk=overrides.correspondent_id).first()
        if overrides and overrides.correspondent_id
        else None
    )
    document_type_obj = (
        DocumentType.objects.filter(pk=overrides.document_type_id).first()
        if overrides and overrides.document_type_id
        else None
    )
    owner_obj = (
        User.objects.filter(pk=overrides.owner_id).first()
        if overrides and overrides.owner_id
        else None
    )

    filename = document.original_file if document.original_file else ""
    return {
        "title": overrides.title
        if overrides and overrides.title
        else str(document.original_file),
        "doc_url": "",
        "correspondent": correspondent_obj.name if correspondent_obj else "",
        "document_type": document_type_obj.name if document_type_obj else "",
        "owner_username": owner_obj.username if owner_obj else "",
        "filename": filename,
        "current_filename": filename,
        "added": timezone.localtime(timezone.now()),
        "created": overrides.created if overrides else None,
        "id": "",
        "custom_fields": [
            CustomFieldInstance(
                field=field,
                **{
                    CustomFieldInstance.get_value_field_name(
                        field.data_type,
                    ): overrides.custom_fields[field.pk],
                },
            )
            for field in CustomField.objects.filter(
                pk__in=overrides.custom_fields or {},
            )
        ],
    }


def execute_email_action(
    action: WorkflowAction,
    document: Document | ConsumableDocument,
    context: dict,
    logging_group,
    original_file: Path,
    trigger_type: WorkflowTrigger.WorkflowTriggerType,
) -> None:
    """
    Execute an email action for a workflow.
    """

    if not settings.EMAIL_ENABLED:
        logger.error(
            "Email backend has not been configured, cannot send email notifications",
            extra={"group": logging_group},
        )
        return

    try:
        subject = (
            parse_w_workflow_placeholders(
                action.email.subject,
                context["correspondent"],
                context["document_type"],
                context["owner_username"],
                context["added"],
                context["filename"],
                context["current_filename"],
                context["created"],
                context["title"],
                context["doc_url"],
                context["id"],
                custom_fields=context["custom_fields"],
            )
            if action.email.subject
            else ""
        )
        body = (
            parse_w_workflow_placeholders(
                action.email.body,
                context["correspondent"],
                context["document_type"],
                context["owner_username"],
                context["added"],
                context["filename"],
                context["current_filename"],
                context["created"],
                context["title"],
                context["doc_url"],
                context["id"],
                custom_fields=context["custom_fields"],
            )
            if action.email.body
            else ""
        )

        attachments: list[EmailAttachment] = []
        if action.email.include_document:
            attachment: EmailAttachment | None = None
            if trigger_type in [
                WorkflowTrigger.WorkflowTriggerType.DOCUMENT_UPDATED,
                WorkflowTrigger.WorkflowTriggerType.SCHEDULED,
            ] and isinstance(document, Document):
                friendly_name = (
                    Path(context["current_filename"]).name
                    if context["current_filename"]
                    else document.source_path.name
                )
                attachment = EmailAttachment(
                    path=document.source_path,
                    mime_type=document.mime_type,
                    friendly_name=friendly_name,
                )
            elif original_file:
                friendly_name = (
                    Path(context["current_filename"]).name
                    if context["current_filename"]
                    else original_file.name
                )
                attachment = EmailAttachment(
                    path=original_file,
                    mime_type=document.mime_type,
                    friendly_name=friendly_name,
                )
            if attachment:
                attachments = [attachment]

        n_messages = send_email(
            subject=subject,
            body=body,
            to=action.email.to.split(","),
            attachments=attachments,
        )
        logger.debug(
            f"Sent {n_messages} notification email(s) to {action.email.to}",
            extra={"group": logging_group},
        )
    except Exception as e:
        logger.exception(
            f"Error occurred sending notification email: {e}",
            extra={"group": logging_group},
        )


def _delayed_webhook_key(action_id: int, document_id: int) -> str:
    return f"delayed_webhook_{action_id}_{document_id}"


def _matches_a_workflow_of(action: WorkflowAction, document: Document) -> bool:
    return any(
        matching.document_matches_workflow(document, workflow, trigger_type)
        for workflow in action.workflows.filter(enabled=True)
        for trigger_type in set(
            workflow.triggers.exclude(
                type=WorkflowTrigger.WorkflowTriggerType.CONSUMPTION,
            ).values_list("type", flat=True),
        )
    )


def execute_webhook_action(
    action: WorkflowAction,
    document: Document | ConsumableDocument,
    context: dict,
    logging_group,
    original_file: Path,
) -> None:
    """
    Homelab: with PAPERLESS_WEBHOOK_DELAY_SECONDS the webhook of a stored document waits, so that
    the edits made right after the upload are in it. Every new run restarts the wait: the last
    one owns the token and only its task sends. The task waits in Redis, not in a worker.
    """
    delay = settings.WEBHOOKS_DELAY_SECONDS
    if delay <= 0 or not isinstance(document, Document):
        send_webhook_action(action, document, context, logging_group, original_file)
        return

    token = uuid.uuid4().hex
    cache.set(
        _delayed_webhook_key(action.pk, document.pk),
        token,
        delay + _DELAYED_WEBHOOK_TOKEN_SECONDS,
    )
    send_delayed_webhook.apply_async(
        kwargs={
            "action_id": action.pk,
            "document_id": document.pk,
            "token": token,
            # A manual run can force the action on a document that does not match.
            "check_match": _matches_a_workflow_of(action, document),
        },
        countdown=delay,
    )
    logger.info(
        f"Webhook to {action.webhook.url} for document {document.pk} waits {delay} s",
        extra={"group": logging_group},
    )


@shared_task
def send_delayed_webhook(
    *,
    action_id: int,
    document_id: int,
    token: str,
    check_match: bool,
) -> None:
    # A lost token (Redis flushed) sends anyway: a double webhook is better than none.
    if cache.get(_delayed_webhook_key(action_id, document_id), token) != token:
        logger.info(
            f"Delayed webhook for document {document_id} replaced by a newer one",
        )
        return
    action = WorkflowAction.objects.filter(pk=action_id, webhook__isnull=False).first()
    # The default manager leaves out the documents in the trash.
    document = Document.objects.filter(pk=document_id).first()
    if action is None or document is None:
        logger.info(
            f"Delayed webhook for document {document_id} dropped: document or action deleted",
        )
        return
    if check_match and not _matches_a_workflow_of(action, document):
        logger.info(
            f"Delayed webhook for document {document_id} dropped: it no longer matches",
        )
        return
    send_webhook_action(
        action,
        document,
        build_workflow_action_context(document, None),
        None,
        document.source_path,
        # The original name is the one of the upload (often "Download.pdf"): send the current title.
        file_name=document.get_public_filename(),
    )


def send_webhook_action(
    action: WorkflowAction,
    document: Document | ConsumableDocument,
    context: dict,
    logging_group,
    original_file: Path,
    *,
    file_name: str | None = None,
) -> None:
    try:
        data = {}
        if action.webhook.use_params:
            if action.webhook.params:
                try:
                    for key, value in action.webhook.params.items():
                        data[key] = parse_w_workflow_placeholders(
                            value,
                            context["correspondent"],
                            context["document_type"],
                            context["owner_username"],
                            context["added"],
                            context["filename"],
                            context["current_filename"],
                            context["created"],
                            context["title"],
                            context["doc_url"],
                            context["id"],
                            custom_fields=context["custom_fields"],
                        )
                except Exception as e:
                    logger.error(
                        f"Error occurred parsing webhook params: {e}",
                        extra={"group": logging_group},
                    )
        elif action.webhook.body:
            data = parse_w_workflow_placeholders(
                action.webhook.body,
                context["correspondent"],
                context["document_type"],
                context["owner_username"],
                context["added"],
                context["filename"],
                context["current_filename"],
                context["created"],
                context["title"],
                context["doc_url"],
                context["id"],
                custom_fields=context["custom_fields"],
            )
        headers = {}
        if action.webhook.headers:
            try:
                headers = {str(k): str(v) for k, v in action.webhook.headers.items()}
            except Exception as e:
                logger.error(
                    f"Error occurred parsing webhook headers: {e}",
                    extra={"group": logging_group},
                )
        files = None
        if action.webhook.include_document:
            with original_file.open("rb") as f:
                files = {
                    "file": (
                        file_name
                        or (
                            str(context["filename"])
                            if context["filename"]
                            else original_file.name
                        ),
                        f.read(),
                        document.mime_type,
                    ),
                }
        send_webhook.apply_async(
            kwargs={
                "url": action.webhook.url,
                "data": data,
                "headers": headers,
                "files": files,
                "as_json": action.webhook.as_json,
            },
        )
        logger.debug(
            f"Webhook to {action.webhook.url} queued",
            extra={"group": logging_group},
        )
    except Exception as e:
        logger.exception(
            f"Error occurred sending webhook: {e}",
            extra={"group": logging_group},
        )


def execute_password_removal_action(
    action: WorkflowAction,
    document: Document | ConsumableDocument,
    logging_group,
    source_file: Path | None = None,
) -> None:
    """
    Try to remove a password from a document using the configured list.
    """
    passwords = action.passwords
    if not passwords:
        logger.warning(
            "Workflow action %s has no configured unlock values",
            action.pk,
            extra={"group": logging_group},
        )
        return

    passwords = [p.strip() for p in passwords if p.strip()]

    if isinstance(document, ConsumableDocument):
        # hook the consumption-finished signal to attempt password removal later
        def handler(sender, **kwargs):
            consumed_document: Document = kwargs.get("document")
            if consumed_document is not None:
                execute_password_removal_action(
                    action,
                    consumed_document,
                    logging_group,
                    source_file=kwargs.get("original_file"),
                )
            document_consumption_finished.disconnect(handler)

        document_consumption_finished.connect(handler, weak=False)
        return

    # import here to avoid circular dependency
    from documents.bulk_edit import remove_password

    for password in passwords:
        try:
            remove_password(
                [document.id],
                password=password,
                update_document=True,
                user=document.owner,
                source_paths_by_id={document.id: source_file} if source_file else None,
            )
            logger.info(
                "Unlocked document %s using workflow action %s",
                document.pk,
                action.pk,
                extra={"group": logging_group},
            )
            return
        except ValueError:
            logger.warning(
                "Workflow action %s could not unlock document %s with one configured value",
                action.pk,
                document.pk,
                extra={"group": logging_group},
            )

    logger.error(
        "Workflow action %s could not unlock document %s with any configured value",
        action.pk,
        document.pk,
        extra={"group": logging_group},
    )


def execute_move_to_trash_action(
    action: WorkflowAction,
    document: Document | ConsumableDocument,
    logging_group: uuid.UUID | None,
) -> None:
    """
    Execute a move to trash action for a workflow on an existing document or a
    document in consumption. In case of an existing document it soft-deletes
    the document. In case of consumption it aborts consumption and deletes the
    file.
    """
    if isinstance(document, Document):
        document.delete()
        logger.debug(
            f"Moved document {document} to trash",
            extra={"group": logging_group},
        )
    else:
        if document.original_file.exists():
            document.original_file.unlink()
        logger.info(
            f"Workflow move to trash action triggered during consumption, "
            f"deleting file {document.original_file}",
            extra={"group": logging_group},
        )
        raise StopConsumeTaskError(
            "Document deleted by workflow action during consumption",
        )
