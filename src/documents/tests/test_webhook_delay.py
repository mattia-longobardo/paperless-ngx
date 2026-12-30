from unittest import mock

import pytest
from django.core.cache import cache

from documents.models import Document
from documents.models import DocumentType
from documents.models import Workflow
from documents.models import WorkflowAction
from documents.models import WorkflowActionWebhook
from documents.models import WorkflowTrigger
from documents.signals.handlers import run_workflows
from documents.signals.handlers import run_workflows_updated
from documents.workflows.actions import send_delayed_webhook

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def payroll():
    return DocumentType.objects.create(name="Payroll")


@pytest.fixture
def workflow(payroll):
    trigger = WorkflowTrigger.objects.create(
        type=WorkflowTrigger.WorkflowTriggerType.DOCUMENT_UPDATED,
        filter_has_document_type=payroll,
    )
    action = WorkflowAction.objects.create(
        type=WorkflowAction.WorkflowActionType.WEBHOOK,
        webhook=WorkflowActionWebhook.objects.create(
            url="https://ledger.example.test/imports",
            use_params=True,
            params={"title": "{{ doc_title }}"},
            include_document=True,
        ),
    )
    workflow = Workflow.objects.create(name="Ledger", order=0)
    workflow.triggers.add(trigger)
    workflow.actions.add(action)
    return workflow


@pytest.fixture
def document(payroll, settings, tmp_path):
    settings.WEBHOOKS_DELAY_SECONDS = 300
    settings.PUBLIC_FILENAME_INCLUDE_DATE = False
    settings.ORIGINALS_DIR = tmp_path
    (tmp_path / "stored.pdf").write_bytes(b"%PDF-1.7")
    return Document.objects.create(
        title="Download",
        original_filename="Download.pdf",
        filename="stored.pdf",
        mime_type="application/pdf",
        checksum="delay",
        document_type=payroll,
    )


@pytest.fixture
def queued():
    with mock.patch.object(send_delayed_webhook, "apply_async") as apply_async:
        yield apply_async


@pytest.fixture
def sent():
    with mock.patch(
        "documents.workflows.actions.send_webhook.apply_async",
    ) as apply_async:
        yield apply_async


def _update(document, title=None):
    if title:
        Document.objects.filter(pk=document.pk).update(title=title)
    run_workflows_updated(sender=Document, document=document)


def _fire(call):
    send_delayed_webhook(**call.kwargs["kwargs"])


@pytest.mark.usefixtures("workflow")
def test_waits_and_sends_only_the_last_version(document, queued, sent):
    _update(document)
    _update(document, "December 2026")

    sent.assert_not_called()
    assert [call.kwargs["countdown"] for call in queued.call_args_list] == [300, 300]

    for call in queued.call_args_list:
        _fire(call)

    sent.assert_called_once()
    webhook = sent.call_args.kwargs["kwargs"]
    assert webhook["data"] == {"title": "December 2026"}
    assert webhook["files"]["file"] == (
        "December 2026.pdf",
        b"%PDF-1.7",
        "application/pdf",
    )


@pytest.mark.usefixtures("workflow")
def test_documents_do_not_replace_each_other(
    document,
    payroll,
    queued,
    sent,
    tmp_path,
):
    (tmp_path / "other.pdf").write_bytes(b"%PDF-1.7")
    other = Document.objects.create(
        title="Other",
        filename="other.pdf",
        mime_type="application/pdf",
        checksum="other",
        document_type=payroll,
    )
    _update(document)
    _update(other)
    for call in queued.call_args_list:
        _fire(call)
    assert sent.call_count == 2


@pytest.mark.usefixtures("workflow")
def test_sends_when_the_token_is_lost(document, queued, sent):
    _update(document)
    cache.clear()
    _fire(queued.call_args)
    sent.assert_called_once()


@pytest.mark.parametrize("change", ["trash", "type", "disabled", "action"])
def test_drops_what_must_no_longer_be_sent(change, workflow, document, queued, sent):
    _update(document)
    if change == "trash":
        document.delete()
    elif change == "type":
        Document.objects.filter(pk=document.pk).update(document_type=None)
    elif change == "disabled":
        Workflow.objects.update(enabled=False)
    else:
        workflow.actions.get().delete()
    _fire(queued.call_args)
    sent.assert_not_called()


def test_forced_manual_run_is_sent(workflow, document, queued, sent):
    Document.objects.filter(pk=document.pk).update(document_type=None)
    run_workflows(
        WorkflowTrigger.WorkflowTriggerType.MANUAL,
        document,
        workflow_to_run=workflow,
        skip_matching=True,
    )
    _fire(queued.call_args)
    sent.assert_called_once()


@pytest.mark.usefixtures("workflow")
def test_no_delay_sends_at_once_with_the_original_name(
    document,
    settings,
    queued,
    sent,
):
    settings.WEBHOOKS_DELAY_SECONDS = 0
    _update(document)
    queued.assert_not_called()
    assert sent.call_args.kwargs["kwargs"]["files"]["file"][0] == "Download.pdf"
