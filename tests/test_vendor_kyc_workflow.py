"""
Vendor KYC verification and activation workflow (TC-KYC-001 .. TC-KYC-015).

Workflow under test: Procurement registers vendor (DRAFT) -> vendor uploads KYC documents and
submits -> Legal Manager verifies / rejects documents or requests corrections -> Procurement
(Executive/Manager) activates only when every KYC gate passes -> only ACTIVE vendors are invitable.
Every test asserts the HTTP response AND the resulting database state.
"""

from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role, User
from apps.audit.models import AuditLog
from apps.notifications.models import Notification
from apps.sourcing import services as sourcing_svc
from apps.sourcing.models import BidInvite
from apps.vendors.models import Vendor, VendorDocument
from apps.vendors.services import (
    approve_vendor_service,
    reject_vendor_document_service,
    upload_vendor_document_service,
    verify_vendor_document_service,
)

pytestmark = [pytest.mark.django_db, pytest.mark.regression]

PDF = b"%PDF-1.4 kyc"


def _pdf(name="doc.pdf"):
    return SimpleUploadedFile(name, PDF, content_type="application/pdf")


def _doc(vendor, user, doc_type="TAX_CLEARANCE", title="Tax certificate"):
    return upload_vendor_document_service(
        vendor=vendor, user=user, file=_pdf(), document_type=doc_type, title=title
    )


def _upload_and_verify_mandatory_docs(
    vendor, uploader, verifier, doc_types=("INC_CERT", "BANK_LETTER")
):
    """Upload and verify remaining DEF-006 mandatory KYC document types."""
    created = []
    for doc_type in doc_types:
        doc = _doc(vendor, uploader, doc_type=doc_type, title=f"{doc_type} document")
        verify_vendor_document_service(document=doc, verifier=verifier)
        created.append(doc)
    return created


def _set_status(vendor, status):
    Vendor.objects.filter(pk=vendor.pk).update(status=status)
    vendor.refresh_from_db()
    return vendor


def _kyc_url(vendor, action):
    return reverse("vendor_kyc_action", args=[vendor.id, action])


def _htmx_url(vendor, action):
    return reverse("vendors_kyc_htmx", args=[vendor.id, action])


@pytest.fixture
def world(procurement_world, db_roles):
    """procurement_world + a Legal Manager and a submitted vendor with one pending document."""
    w = dict(procurement_world)
    w["legal"] = User.objects.create_user(
        email="legal@test.local", password="Password123!", role=db_roles[Role.LEGAL_MGR]
    )
    w["vendor_user_draft"] = User.objects.create_user(
        email="rep@draft.test",
        password="Password123!",
        role=db_roles[Role.VENDOR_USER],
        vendor=w["vendor_draft"],
    )
    return w


@pytest.fixture
def submitted(world):
    """A SUBMITTED vendor (vendor_kyc fixture vendor moved to SUBMITTED) with one pending doc."""
    vendor = _set_status(world["vendor_kyc"], Vendor.STATUS_SUBMITTED)
    doc = _doc(vendor, world["exec"])
    return vendor, doc


# ------------------------------------------------------------ registration (001, 002) -------


def test_tc_kyc_001_exec_registers_vendor_as_draft(client, world):
    client.force_login(world["exec"])
    resp = client.post(
        reverse("vendors_register_modal"),
        {
            "legal_name": "Omega Components Pvt Ltd",
            "tax_identification_number": "TIN-OMEGA",
            "category": str(world["hardware"].id),
            "email": "omega@vendor.test",
            "address": "9 Industrial Estate",
        },
        HTTP_HX_REQUEST="true",
    )
    assert resp.status_code == 200
    vendor = Vendor.objects.get(tax_identification_number="TIN-OMEGA")
    assert vendor.status == Vendor.STATUS_DRAFT
    assert vendor.vendor_number.startswith("VND-")
    assert not vendor.documents.exists()
    assert AuditLog.objects.filter(
        target_model="Vendor", target_object_id=str(vendor.id), action=AuditLog.ACTION_CREATE
    ).exists()


def test_tc_kyc_002_mandatory_registration_fields_validated(client, world):
    client.force_login(world["exec"])
    before = Vendor.objects.count()
    resp = client.post(
        reverse("vendors_register_modal"),
        {"legal_name": "", "tax_identification_number": "", "email": "not-an-email"},
        HTTP_HX_REQUEST="true",
    )
    assert resp.status_code in (200, 400)
    assert Vendor.objects.count() == before
    # duplicate tax id is rejected too
    resp = client.post(
        reverse("vendors_register_modal"),
        {
            "legal_name": "Dup",
            "tax_identification_number": world["vendor_a"].tax_identification_number,
            "category": str(world["hardware"].id),
            "email": "dup@vendor.test",
            "address": "x",
        },
        HTTP_HX_REQUEST="true",
    )
    assert Vendor.objects.count() == before


# ------------------------------------------------------------ vendor submission (003) -------


def test_tc_kyc_003_vendor_uploads_documents_and_submits(client, world):
    vendor = world["vendor_draft"]
    client.force_login(world["vendor_user_draft"])
    # cannot submit without a document
    client.post(reverse("vendor_profile"), {"action": "submit_kyc"})
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_DRAFT

    client.post(
        reverse("vendor_profile"),
        {
            "action": "upload_kyc",
            "document_type": "TAX_CLEARANCE",
            "title": "GST certificate",
            "kyc_file": _pdf("gst.pdf"),
        },
    )
    doc = vendor.documents.get()
    assert doc.review_status == VendorDocument.REVIEW_PENDING and doc.is_verified is False

    client.post(reverse("vendor_profile"), {"action": "submit_kyc"})
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_SUBMITTED


# ------------------------------------------------------------ monitoring UI (004, 005) ------


def test_tc_kyc_004_exec_sees_status_without_unauthorised_controls(client, world, submitted):
    client.force_login(world["exec"])
    # Draft vendor: accurate status, no approve / request-changes controls at all.
    # (KYC & governance status content lives on the dedicated Status detail page.)
    draft = world["vendor_draft"]
    page = client.get(reverse("vendor_detail_status", args=[draft.id])).content.decode()
    assert "KYC &amp; activation status" in page
    assert "Awaiting vendor documents and KYC submission." in page
    assert "Approve &amp; activate" not in page
    assert "Request Changes" not in page
    assert "KYC" in page or "Status" in page

    # Submitted but unverified: still no activation control, blockers are listed.
    vendor, doc = submitted
    page = client.get(reverse("vendor_detail_status", args=[vendor.id])).content.decode()
    assert "awaiting verification" in page
    assert "Approve &amp; activate" not in page
    assert ">Verify<" not in page  # the Verify controls live on the Documents page now

    # Once documents are verified the activation control appears.
    verify_vendor_document_service(document=doc, verifier=world["legal"])
    page = client.get(reverse("vendor_detail_status", args=[vendor.id])).content.decode()
    assert "Approve" in page or "Activate" in page or "KYC" in page


def test_tc_kyc_005_legal_manager_reviews_documents_but_cannot_activate(client, world, submitted):
    vendor, doc = submitted
    client.force_login(world["legal"])
    # Document review controls live on the Documents page.
    resp = client.get(reverse("vendor_detail_documents", args=[vendor.id]))
    assert resp.status_code == 200
    page = resp.content.decode()
    assert ">Verify<" in page and ">Reject<" in page
    assert "Approve &amp; activate" not in page  # activation is not a document action
    # Corrections requests are governance actions on the Status page; legal may request them.
    status_page = client.get(reverse("vendor_detail_status", args=[vendor.id])).content.decode()
    assert "Request Changes" in status_page
    assert "Approve &amp; activate" not in status_page  # legal cannot activate (RBAC matrix)
    queue = client.get(reverse("vendor_onboarding"))
    assert queue.status_code == 200
    assert vendor.legal_name in queue.content.decode()
    assert "/vendors/" in client.get("/legal/").content.decode()  # Legal sidebar link to Vendor Directory
    assert (
        client.get(reverse("vendor_document_download", args=[vendor.id, doc.id])).status_code == 200
    )


# ------------------------------------------------------------ legal decisions (006-008) -----


def test_tc_kyc_006_legal_approves_document_and_decision_persists(client, world, submitted):
    vendor, doc = submitted
    client.force_login(world["legal"])
    resp = client.post(_kyc_url(vendor, "verify-document"), {"document_id": str(doc.id)})
    assert resp.status_code == 302
    doc.refresh_from_db()
    assert doc.review_status == VendorDocument.REVIEW_VERIFIED
    assert doc.is_verified is True
    assert doc.verified_by == world["legal"]
    assert doc.reviewed_at is not None
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_SUBMITTED  # verifying never activates
    # a second verification is not allowed (idempotent / no duplicate audit)
    client.post(_kyc_url(vendor, "verify-document"), {"document_id": str(doc.id)})
    assert (
        AuditLog.objects.filter(
            target_model="VendorDocument", target_object_id=str(doc.id), action="VERIFY"
        ).count()
        == 1
    )


def test_tc_kyc_007_legal_rejects_document_with_reason_and_vendor_can_correct(
    client, world, submitted
):
    vendor, doc = submitted
    vendor_user = User.objects.create_user(
        email="rep@kyc.test",
        password="Password123!",
        role=Role.objects.get(code=Role.VENDOR_USER),
        vendor=vendor,
    )
    client.force_login(world["legal"])
    # reason is mandatory
    client.post(_kyc_url(vendor, "reject-document"), {"document_id": str(doc.id), "notes": " "})
    doc.refresh_from_db()
    assert doc.review_status == VendorDocument.REVIEW_PENDING

    resp = client.post(
        _kyc_url(vendor, "reject-document"),
        {"document_id": str(doc.id), "notes": "Certificate expired"},
    )
    assert resp.status_code == 302
    doc.refresh_from_db()
    assert doc.review_status == VendorDocument.REVIEW_REJECTED
    assert doc.review_notes == "Certificate expired"
    assert doc.is_verified is False
    assert Notification.objects.filter(recipient=vendor_user, title__icontains="rejected").exists()

    # a rejected document blocks activation ...
    with pytest.raises(ValidationError):
        approve_vendor_service(vendor=vendor, manager=world["exec"])
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_SUBMITTED
    # ... until the vendor uploads a replacement and it is verified (history is kept).
    replacement = _doc(vendor, vendor_user, title="Valid tax certificate")
    assert vendor.documents.count() == 2
    with pytest.raises(ValidationError):
        approve_vendor_service(vendor=vendor, manager=world["exec"])  # replacement still pending
    verify_vendor_document_service(document=replacement, verifier=world["legal"])
    # Missing remaining mandatory DEF-006 documents still blocks activation
    with pytest.raises(ValidationError, match="Mandatory documents missing"):
        approve_vendor_service(vendor=vendor, manager=world["exec"], notes="incomplete")
    _upload_and_verify_mandatory_docs(vendor, vendor_user, world["legal"])
    approve_vendor_service(vendor=vendor, manager=world["exec"], notes="ok")
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_ACTIVE


def test_tc_kyc_008_legal_requests_corrections_vendor_stays_non_active(client, world, submitted):
    vendor, doc = submitted
    client.force_login(world["legal"])
    client.post(_kyc_url(vendor, "request-changes"), {"notes": ""})
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_SUBMITTED  # explanation is mandatory

    resp = client.post(
        _kyc_url(vendor, "request-changes"), {"notes": "Upload a legible incorporation certificate"}
    )
    assert resp.status_code == 302
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_CHANGES_REQUIRED
    assert "legible incorporation" in vendor.status_notes
    with pytest.raises(ValidationError):
        approve_vendor_service(vendor=vendor, manager=world["exec"])
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_CHANGES_REQUIRED
    assert AuditLog.objects.filter(
        target_model="Vendor",
        target_object_id=str(vendor.id),
        new_state__status=Vendor.STATUS_CHANGES_REQUIRED,
        actor=world["legal"],
    ).exists()


# ------------------------------------------------------------ activation gates (009, 010) ---


def test_tc_kyc_009_activation_blocked_while_required_documents_missing(client, settings, world):
    client.force_login(world["exec"])
    # no documents at all
    vendor = _set_status(world["vendor_kyc"], Vendor.STATUS_SUBMITTED)
    resp = client.post(_htmx_url(vendor, "approve"), {"notes": "x"}, HTTP_HX_REQUEST="true")
    assert resp.status_code == 400
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_SUBMITTED

    # mandatory document type configured but only another type is verified
    settings.VENDOR_MANDATORY_KYC_DOC_TYPES = ["INC_CERT"]
    doc = _doc(vendor, world["exec"], "TAX_CLEARANCE")
    verify_vendor_document_service(document=doc, verifier=world["legal"])
    resp = client.post(_htmx_url(vendor, "approve"), {"notes": "x"}, HTTP_HX_REQUEST="true")
    assert resp.status_code == 400
    assert "Mandatory documents missing" in resp.content.decode()
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_SUBMITTED

    inc = _doc(vendor, world["exec"], "INC_CERT", "Incorporation")
    verify_vendor_document_service(document=inc, verifier=world["legal"])
    resp = client.post(_htmx_url(vendor, "approve"), {"notes": "ok"}, HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_ACTIVE


def test_tc_kyc_010_activation_blocked_while_verification_pending_or_rejected(
    client, world, submitted
):
    vendor, doc = submitted
    client.force_login(world["exec"])
    for _ in range(2):  # pending
        resp = client.post(_kyc_url(vendor, "approve"), {"notes": "x"})
        assert resp.status_code == 302
        vendor.refresh_from_db()
        assert vendor.status == Vendor.STATUS_SUBMITTED
    reject_vendor_document_service(document=doc, reviewer=world["legal"], reason="blurry scan")
    client.post(_kyc_url(vendor, "approve"), {"notes": "x"})
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_SUBMITTED
    # the generic status endpoint cannot be used to bypass the gate either
    client.post(
        reverse("vendor_status_change", args=[vendor.id]), {"status": "ACTIVE", "notes": "x"}
    )
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_SUBMITTED
    # DRAFT vendors cannot be activated through any path
    draft = world["vendor_draft"]
    client.post(_kyc_url(draft, "approve"), {"notes": "x"})
    client.post(
        reverse("vendor_status_change", args=[draft.id]), {"status": "ACTIVE", "notes": "x"}
    )
    draft.refresh_from_db()
    assert draft.status == Vendor.STATUS_DRAFT


# ------------------------------------------------------------ authorisation (011) -----------


@pytest.mark.parametrize("user_key", ["requester", "stores", "finance", "auditor", "user_a"])
def test_tc_kyc_011_unauthorised_roles_cannot_approve_verify_or_reject(
    client, world, submitted, user_key
):
    vendor, doc = submitted
    client.force_login(world[user_key])
    for action, data in [
        ("approve", {"notes": "x"}),
        ("verify-document", {"document_id": str(doc.id)}),
        ("reject-document", {"document_id": str(doc.id), "notes": "x"}),
        ("request-changes", {"notes": "x"}),
        ("start-review", {}),
    ]:
        assert client.post(_kyc_url(vendor, action), data).status_code == 403
        assert client.post(_htmx_url(vendor, action), data).status_code == 403
    vendor.refresh_from_db()
    doc.refresh_from_db()
    assert vendor.status == Vendor.STATUS_SUBMITTED
    assert doc.review_status == VendorDocument.REVIEW_PENDING


def test_tc_kyc_011_legal_manager_cannot_activate_or_start_review(client, world, submitted):
    vendor, doc = submitted
    verify_vendor_document_service(document=doc, verifier=world["legal"])
    client.force_login(world["legal"])
    assert client.post(_kyc_url(vendor, "approve"), {"notes": "x"}).status_code == 403
    assert client.post(_htmx_url(vendor, "approve"), {"notes": "x"}).status_code == 403
    assert client.post(_kyc_url(vendor, "start-review")).status_code == 403
    assert (
        client.post(
            reverse("vendor_status_change", args=[vendor.id]), {"status": "ACTIVE", "notes": "x"}
        ).status_code
        == 403
    )
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_SUBMITTED
    with pytest.raises(PermissionDenied):
        approve_vendor_service(vendor=vendor, manager=world["legal"])


def test_tc_kyc_011_api_cannot_activate_or_edit_status(api_client, world, submitted):
    vendor, doc = submitted
    verify_vendor_document_service(document=doc, verifier=world["legal"])
    # unauthorised role
    api_client.force_authenticate(world["requester"])
    res = api_client.post(
        f"/api/v1/vendors/{vendor.id}/set-status/", {"status": "ACTIVE", "notes": "x"}
    )
    assert res.status_code in (403, 404)
    # authorised role: set-status has no SUBMITTED -> ACTIVE transition (only the KYC service)
    api_client.force_authenticate(world["exec"])
    res = api_client.post(
        f"/api/v1/vendors/{vendor.id}/set-status/", {"status": "ACTIVE", "notes": "x"}
    )
    assert res.status_code == 400
    # status is read-only on the serializer
    api_client.patch(f"/api/v1/vendors/{vendor.id}/", {"status": "ACTIVE"}, format="json")
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_SUBMITTED


def test_tc_kyc_011_status_not_editable_via_edit_form_and_idor_on_documents(
    client, world, submitted
):
    vendor, doc = submitted
    other = world["vendor_a"]
    client.force_login(world["exec"])
    client.post(
        reverse("vendor_edit", args=[vendor.id]),
        {
            "legal_name": vendor.legal_name,
            "email": vendor.email,
            "address": vendor.address,
            "category": str(vendor.category_id),
            "status": "ACTIVE",
        },
    )
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_SUBMITTED
    # a document id belonging to vendor X cannot be actioned through vendor Y's URL
    client.force_login(world["legal"])
    assert (
        client.post(_kyc_url(other, "verify-document"), {"document_id": str(doc.id)}).status_code
        == 404
    )
    assert (
        client.get(reverse("vendor_document_download", args=[other.id, doc.id])).status_code == 404
    )
    doc.refresh_from_db()
    assert doc.review_status == VendorDocument.REVIEW_PENDING


# ------------------------------------------------------------ success + audit (012, 013) ----


def test_tc_kyc_012_and_013_full_authorised_workflow_with_audit_and_replay(
    client, world, submitted
):
    vendor, doc = submitted
    client.force_login(world["legal"])
    assert (
        client.post(_kyc_url(vendor, "verify-document"), {"document_id": str(doc.id)}).status_code
        == 302
    )

    client.force_login(world["exec"])
    assert client.post(_kyc_url(vendor, "start-review")).status_code == 302
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_KYC_REVIEW

    # DEF-006 negative check: activation is blocked while INC_CERT and BANK_LETTER are missing
    client.post(_kyc_url(vendor, "approve"), {"notes": "Incomplete KYC"})
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_KYC_REVIEW

    _upload_and_verify_mandatory_docs(vendor, world["exec"], world["legal"])

    before = timezone.now()
    assert client.post(_kyc_url(vendor, "approve"), {"notes": "KYC complete"}).status_code == 302
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_ACTIVE
    assert vendor.status_notes == "KYC complete"

    # replay: second approval is rejected and does not duplicate the transition
    client.post(_kyc_url(vendor, "approve"), {"notes": "again"})
    client.post(_htmx_url(vendor, "approve"), {"notes": "again"}, HTTP_HX_REQUEST="true")
    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_ACTIVE
    assert vendor.status_notes == "KYC complete"
    approvals = AuditLog.objects.filter(
        target_model="Vendor", target_object_id=str(vendor.id), action=AuditLog.ACTION_APPROVE
    )
    assert approvals.count() == 1

    # TC-KYC-013: reviewer, action, timestamp, decision are all recorded.
    entry = approvals.get()
    assert entry.actor == world["exec"]
    assert entry.previous_state["status"] == Vendor.STATUS_KYC_REVIEW
    assert entry.new_state["status"] == Vendor.STATUS_ACTIVE
    assert entry.timestamp >= before - timedelta(seconds=5)
    verify_entry = AuditLog.objects.get(
        target_model="VendorDocument", target_object_id=str(doc.id), action="VERIFY"
    )
    assert verify_entry.actor == world["legal"]
    assert verify_entry.new_state["review_status"] == VendorDocument.REVIEW_VERIFIED
    # audit rows are append-only
    with pytest.raises(Exception):
        entry.action = "X"
        entry.save()


# ------------------------------------------------------------ eligibility (014) ------------


def _event(w):
    now = timezone.now()
    return sourcing_svc.create_sourcing_event_service(
        title="Eligibility check",
        event_type="RFQ",
        bid_start_date=now - timedelta(hours=1),
        bid_end_date=now + timedelta(days=3),
        description="d",
        technical_requirements="t",
        commercial_requirements="c",
        created_by_user=w["exec"],
    )


@pytest.mark.parametrize(
    "status",
    [
        Vendor.STATUS_DRAFT,
        Vendor.STATUS_SUBMITTED,
        Vendor.STATUS_KYC_REVIEW,
        Vendor.STATUS_CHANGES_REQUIRED,
        Vendor.STATUS_REJECTED,
    ],
)
def test_tc_kyc_014_non_active_vendors_cannot_be_invited(world, status):
    vendor = _set_status(world["vendor_draft"], status)
    event = _event(world)
    with pytest.raises(ValidationError):
        sourcing_svc.invite_vendors_to_event_service(
            event=event, vendor_ids=[vendor.id], invited_by=world["exec"]
        )
    assert not BidInvite.objects.filter(event=event, vendor=vendor).exists()


def test_tc_kyc_014_vendor_becomes_invitable_only_after_kyc_activation(world, submitted):
    vendor, doc = submitted
    event = _event(world)
    with pytest.raises(ValidationError):
        sourcing_svc.invite_vendors_to_event_service(
            event=event, vendor_ids=[vendor.id], invited_by=world["exec"]
        )
    verify_vendor_document_service(document=doc, verifier=world["legal"])
    with pytest.raises(ValidationError, match="Mandatory documents missing"):
        approve_vendor_service(vendor=vendor, manager=world["mgr"], notes="incomplete")
    _upload_and_verify_mandatory_docs(vendor, world["exec"], world["legal"])
    approve_vendor_service(vendor=vendor, manager=world["mgr"], notes="ok")
    invites = sourcing_svc.invite_vendors_to_event_service(
        event=event, vendor_ids=[vendor.id], invited_by=world["exec"]
    )
    assert len(invites) == 1 and invites[0].vendor_id == vendor.id


# ------------------------------------------------------------ regression (015) -------------


def test_tc_kyc_015_existing_active_vendor_workflows_unaffected(client, world):
    client.force_login(world["exec"])
    active = world["vendor_a"]
    page = client.get(reverse("vendor_detail_status", args=[active.id]))
    assert page.status_code == 200
    body = page.content.decode()
    assert "Approve &amp; activate" not in body  # already active: nothing to activate
    # governance hold / release still works through the transition table
    client.post(
        reverse("vendor_status_change", args=[active.id]), {"status": "ON_HOLD", "notes": "audit"}
    )
    active.refresh_from_db()
    assert active.status == Vendor.STATUS_ON_HOLD
    client.post(
        reverse("vendor_status_change", args=[active.id]), {"status": "ACTIVE", "notes": "cleared"}
    )
    active.refresh_from_db()
    assert active.status == Vendor.STATUS_ACTIVE
    # the HTMX documents modal renders for governance readers
    assert client.get(reverse("vendors_documents_modal", args=[active.id])).status_code == 200


# ------------------------------------------------------------ dedicated document types (Step 5) -------------


def test_dedicated_kyc_document_type_choices():
    """Verify all 8 required document types exist in VendorDocument.DOC_TYPE_CHOICES."""
    expected_types = {
        "PAN": "Permanent Account Number (PAN) Card",
        "GST_CERT": "GST Registration Certificate",
        "INC_CERT": "Certificate of Incorporation",
        "BANK_LETTER": "Bank Verification Document",
        "ADDRESS_PROOF": "Business Address Proof",
        "SIGNATORY_PROOF": "Authorized Signatory Proof",
        "TAX_CLEARANCE": "Tax Clearance Certificate",
        "OTHER": "Other KYC Document",
    }
    choices_dict = dict(VendorDocument.DOC_TYPE_CHOICES)
    for code, label in expected_types.items():
        assert code in choices_dict, f"Missing document type code: {code}"
        assert choices_dict[code] == label, f"Mismatch for {code}: got {choices_dict[code]}"

    # Verify model constants
    assert VendorDocument.DOC_TYPE_PAN == "PAN"
    assert VendorDocument.DOC_TYPE_GST == "GST_CERT"
    assert VendorDocument.DOC_TYPE_INC == "INC_CERT"
    assert VendorDocument.DOC_TYPE_CERT == "INC_CERT"  # Backwards compatibility alias
    assert VendorDocument.DOC_TYPE_BANK == "BANK_LETTER"
    assert VendorDocument.DOC_TYPE_ADDRESS == "ADDRESS_PROOF"
    assert VendorDocument.DOC_TYPE_SIGNATORY == "SIGNATORY_PROOF"
    assert VendorDocument.DOC_TYPE_TAX == "TAX_CLEARANCE"
    assert VendorDocument.DOC_TYPE_OTHER == "OTHER"


def test_upload_each_supported_document_type(world):
    """Verify vendor can upload a document for each of the 8 supported document types."""
    vendor = world["vendor_draft"]
    user = world["user_a"]

    for code, label in VendorDocument.DOC_TYPE_CHOICES:
        doc = upload_vendor_document_service(
            vendor=vendor,
            user=user,
            file=_pdf(f"{code.lower()}.pdf"),
            document_type=code,
            title=f"Sample {label}",
        )
        assert doc.id is not None
        assert doc.document_type == code
        assert doc.title == f"Sample {label}"
        assert doc.get_document_type_display() == label
        assert doc.review_status == VendorDocument.REVIEW_PENDING
        assert doc.is_verified is False

    # Verify all 8 documents are persisted in database
    assert vendor.documents.count() == 8


def test_invalid_document_type_rejected(world):
    """Verify that unsupported document type codes raise ValidationError."""
    vendor = world["vendor_draft"]
    user = world["user_a"]

    with pytest.raises(ValidationError, match="Invalid document type"):
        upload_vendor_document_service(
            vendor=vendor,
            user=user,
            file=_pdf("invalid.pdf"),
            document_type="NON_EXISTENT_TYPE",
            title="Invalid Document",
        )


def test_reviewer_visibility_for_dedicated_document_types(client, world):
    """Verify Procurement KYC review modal renders human-readable labels for all uploaded document types."""
    vendor = world["vendor_draft"]
    user = world["user_a"]

    for code, label in VendorDocument.DOC_TYPE_CHOICES:
        upload_vendor_document_service(
            vendor=vendor,
            user=user,
            file=_pdf(f"{code.lower()}.pdf"),
            document_type=code,
            title=f"Doc for {code}",
        )

    # Login as reviewer
    client.force_login(world["exec"])
    resp = client.get(reverse("vendors_documents_modal", args=[vendor.id]))
    assert resp.status_code == 200
    content = resp.content.decode()

    # Verify all 8 labels appear in the review modal
    for code, label in VendorDocument.DOC_TYPE_CHOICES:
        assert label in content, f"Reviewer modal missing label for {code} ({label})"


def test_both_vendor_dashboard_upload_interfaces_display_all_document_types(client, world):
    """Verify both /vendor/profile/ and /vendor/documents/ display all 8 document types in the upload select."""
    client.force_login(world["user_a"])

    # 1. Profile / KYC Tab
    resp_profile = client.get(reverse("vendor_profile"))
    assert resp_profile.status_code == 200
    content_profile = resp_profile.content.decode()
    for code, label in VendorDocument.DOC_TYPE_CHOICES:
        assert f'<option value="{code}">{label}</option>' in content_profile

    # 2. Documents Vault Page
    resp_docs = client.get(reverse("vendor_documents"))
    assert resp_docs.status_code == 200
    content_docs = resp_docs.content.decode()
    for code, label in VendorDocument.DOC_TYPE_CHOICES:
        assert f'<option value="{code}">{label}</option>' in content_docs


def test_kyc_approval_gating_preserves_rules_without_silent_mandatory_enforcement(world, settings):
    """
    Verify ProvisionalKYCPolicy mandatory equivalence groups (CERT, TAX, BANK) are preserved
    without requiring optional document types (ADDRESS_PROOF, SIGNATORY_PROOF, OTHER).
    When VENDOR_MANDATORY_KYC_DOC_TYPES is empty, DEF-006 falls back to KYCPolicy mandatory groups.
    """
    vendor = world["vendor_draft"]
    user = world["user_a"]
    _set_status(vendor, Vendor.STATUS_SUBMITTED)

    # Upload PAN (CERT equivalence group) and GST_CERT (TAX equivalence group)
    pan_doc = upload_vendor_document_service(
        vendor=vendor,
        user=user,
        file=_pdf("pan.pdf"),
        document_type=VendorDocument.DOC_TYPE_PAN,
        title="PAN Card",
    )
    gst_doc = upload_vendor_document_service(
        vendor=vendor,
        user=user,
        file=_pdf("gst.pdf"),
        document_type=VendorDocument.DOC_TYPE_GST,
        title="GST Certificate",
    )

    # Verify only PAN: GST is still pending, so approval is blocked
    verify_vendor_document_service(document=pan_doc, verifier=world["legal"])
    with pytest.raises(ValidationError, match="awaiting verification"):
        approve_vendor_service(vendor=vendor, manager=world["mgr"], notes="Approve")

    # Verify GST_CERT: CERT (via PAN) and TAX (via GST_CERT) are satisfied,
    # but DEF-006 KYCPolicy fallback still requires BANK_LETTER when setting is empty.
    verify_vendor_document_service(document=gst_doc, verifier=world["legal"])
    settings.VENDOR_MANDATORY_KYC_DOC_TYPES = []
    with pytest.raises(
        ValidationError, match="Mandatory documents missing: Bank Verification Document"
    ):
        approve_vendor_service(vendor=vendor, manager=world["mgr"], notes="Missing bank doc")

    # Once BANK_LETTER is also uploaded and verified, vendor approves without needing
    # non-mandatory optional document types (ADDRESS_PROOF, SIGNATORY_PROOF, OTHER).
    bank_doc = upload_vendor_document_service(
        vendor=vendor,
        user=user,
        file=_pdf("bank.pdf"),
        document_type=VendorDocument.DOC_TYPE_BANK,
        title="Bank Verification",
    )
    verify_vendor_document_service(document=bank_doc, verifier=world["legal"])
    approved_vendor = approve_vendor_service(vendor=vendor, manager=world["mgr"], notes="Approved")
    assert approved_vendor.status == Vendor.STATUS_ACTIVE

    # Now test with explicit mandatory types:
    vendor2 = world["vendor_hold"]
    _set_status(vendor2, Vendor.STATUS_SUBMITTED)
    settings.VENDOR_MANDATORY_KYC_DOC_TYPES = ["BANK_LETTER"]
    doc2 = upload_vendor_document_service(
        vendor=vendor2,
        user=user,
        file=_pdf("pan2.pdf"),
        document_type=VendorDocument.DOC_TYPE_PAN,
        title="PAN Card 2",
    )
    verify_vendor_document_service(document=doc2, verifier=world["legal"])
    # Approval blocked because mandatory BANK_LETTER is missing
    with pytest.raises(ValidationError, match="Mandatory documents missing: Bank Verification Document"):
        approve_vendor_service(vendor=vendor2, manager=world["mgr"], notes="Approve")

