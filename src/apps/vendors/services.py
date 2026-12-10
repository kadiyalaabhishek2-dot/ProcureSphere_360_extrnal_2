import logging
import secrets
import smtplib
import socket
import string
import time
import uuid
from datetime import timedelta
from typing import List, Optional, Tuple

try:
    import requests
except ImportError:
    requests = None
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import Role, User
from apps.audit.models import AuditLog
from apps.audit.services import create_audit_log_service
from apps.core.validators import (
    check_upload_rate_limit,
    extract_pan_from_gstin,
    is_valid_gstin,
    is_valid_pan,
    normalize_tax_identifier,
    validate_file_upload,
    validate_gstin,
    validate_legal_name,
    validate_no_html_or_script,
    validate_optional_phone_number,
    validate_pan_gstin_consistency,
    validate_pan_number,
    validate_tax_id_number,
)
from apps.notifications.models import Notification
from apps.notifications.services import notify_users, notify_vendor_users

from .brevo_email import build_credentials_html
from .kyc_policy import ProvisionalKYCPolicy
from .models import (
    Vendor,
    VendorCategory,
    VendorContact,
    VendorCredentialDispatch,
    VendorDocument,
    VendorDocumentReviewHistory,
    VendorRiskRecord,
)
from .permissions import can_legal_verify_vendor, can_operate_governance

logger = logging.getLogger(__name__)


@transaction.atomic
def register_vendor_service(
    *,
    legal_name: str,
    tax_identification_number: str,
    category: VendorCategory,
    email: str,
    address: str,
    trade_name: str = "",
    registration_number: str = "",
    phone: str = "",
    bank_name: str = "",
    bank_account_number: str = "",
    bank_routing_code: str = "",
    created_by_user: User = None,
    organization=None,
    pan_number: str = "",
    gstin: str = "",
) -> Vendor:
    """

    Registers a new vendor in DRAFT status with unique vendor number.

    Safely validates and normalizes optional dedicated PAN and GSTIN fields.

    """

    if organization is None and created_by_user:

        organization = getattr(created_by_user, "effective_organization", None)

    legal_name = validate_legal_name(legal_name)
    trade_name = validate_no_html_or_script(trade_name, "Trade name")
    address = validate_no_html_or_script(address, "Address")
    bank_name = validate_no_html_or_script(bank_name, "Bank name")
    trade_name = validate_no_html_or_script(trade_name, "Trade name")
    registration_number = validate_no_html_or_script(registration_number, "Registration number")
    address = validate_no_html_or_script(address, "Address")
    bank_name = validate_no_html_or_script(bank_name, "Bank name")
    tax_identification_number = validate_tax_id_number(tax_identification_number)
    if phone:
        phone = validate_optional_phone_number(phone)

    if Vendor.objects.filter(tax_identification_number=tax_identification_number).exists():

        raise ValidationError(f"Vendor with tax ID '{tax_identification_number}' already exists.")

    email = (email or "").strip().lower()
    if email and Vendor.objects.filter(email__iexact=email).exclude(status=Vendor.STATUS_REJECTED).exists():

        raise ValidationError(f"Vendor with email '{email}' already exists.")

    norm_pan = normalize_tax_identifier(pan_number)

    norm_gstin = normalize_tax_identifier(gstin)

    if norm_pan:

        validate_pan_number(norm_pan)

    if norm_gstin:

        validate_gstin(norm_gstin)

    if norm_pan and norm_gstin:

        validate_pan_gstin_consistency(norm_pan, norm_gstin)

    # Derive recognizable PAN or GSTIN from legacy tax_identification_number if not provided

    clean_tin = normalize_tax_identifier(tax_identification_number)

    if not norm_pan and is_valid_pan(clean_tin):

        norm_pan = clean_tin

    if not norm_gstin and is_valid_gstin(clean_tin):

        norm_gstin = clean_tin

        if not norm_pan:

            norm_pan = extract_pan_from_gstin(clean_tin) or ""

    elif norm_gstin and not norm_pan:

        norm_pan = extract_pan_from_gstin(norm_gstin) or ""

    from apps.core.services import generate_document_number

    vendor_number = generate_document_number(Vendor, "vendor_number", "VND")

    vendor = Vendor.objects.create(
        legal_name=legal_name,
        trade_name=trade_name,
        vendor_number=vendor_number,
        tax_identification_number=tax_identification_number,
        pan_number=norm_pan,
        gstin=norm_gstin,
        registration_number=registration_number,
        organization=organization,
        category=category,
        email=email,
        phone=phone,
        address=address,
        bank_name=bank_name,
        bank_account_number=bank_account_number,
        bank_routing_code=bank_routing_code,
        status=Vendor.STATUS_DRAFT,
        created_by=created_by_user,
    )

    AuditLog.objects.create(
        actor=created_by_user,
        action=AuditLog.ACTION_CREATE,
        target_model="Vendor",
        target_object_id=str(vendor.id),
        new_state={
            "status": vendor.status,
            "vendor_number": vendor.vendor_number,
            "legal_name": vendor.legal_name,
            "pan_number": vendor.pan_number,
            "gstin": vendor.gstin,
        },
    )

    return vendor


@transaction.atomic
def update_vendor_service(
    *,
    vendor: Vendor,
    actor: User,
    legal_name: str,
    trade_name: str,
    email: str,
    phone: str,
    address: str,
    category: VendorCategory,
    bank_name: str,
    bank_account_number: str,
    bank_routing_code: str,
) -> Vendor:
    """

    Updates vendor master information. Allowed for Procurement Executives/Managers only.

    Audit-logged with previous and new state.

    """

    if not can_operate_governance(actor):

        raise PermissionDenied("Only Procurement Executives/Managers can edit vendor information.")

    legal_name = validate_legal_name(legal_name)
    trade_name = validate_no_html_or_script(trade_name, "Trade name")
    address = validate_no_html_or_script(address, "Address")
    bank_name = validate_no_html_or_script(bank_name, "Bank name")
    if phone:
        phone = validate_optional_phone_number(phone)

    previous_state = {
        "legal_name": vendor.legal_name,
        "trade_name": vendor.trade_name,
        "email": vendor.email,
        "phone": vendor.phone,
        "address": vendor.address,
        "category": str(vendor.category_id),
        "bank_name": vendor.bank_name,
        "bank_account_number": vendor.bank_account_number,
        "bank_routing_code": vendor.bank_routing_code,
    }

    vendor.legal_name = legal_name

    vendor.trade_name = trade_name

    vendor.email = email

    vendor.phone = phone

    vendor.address = address

    vendor.category = category

    vendor.bank_name = bank_name

    vendor.bank_account_number = bank_account_number

    vendor.bank_routing_code = bank_routing_code

    vendor.save(
        update_fields=[
            "legal_name",
            "trade_name",
            "email",
            "phone",
            "address",
            "category",
            "bank_name",
            "bank_account_number",
            "bank_routing_code",
            "updated_at",
        ]
    )

    create_audit_log_service(
        actor=actor,
        action=AuditLog.ACTION_UPDATE,
        target_model="Vendor",
        target_object_id=str(vendor.id),
        previous_state=previous_state,
        new_state={
            "legal_name": vendor.legal_name,
            "trade_name": vendor.trade_name,
            "email": vendor.email,
            "phone": vendor.phone,
            "address": vendor.address,
            "category": str(vendor.category_id),
            "bank_name": vendor.bank_name,
            "bank_account_number": vendor.bank_account_number,
            "bank_routing_code": vendor.bank_routing_code,
        },
    )

    return vendor


# Statuses that are safe to delete (no workflow impact)

_DELETABLE_STATUSES = {Vendor.STATUS_DRAFT, Vendor.STATUS_REJECTED}


@transaction.atomic
def delete_vendor_service(*, vendor: Vendor, actor: User) -> None:
    """

    Permanently deletes a vendor record. Only allowed for DRAFT or REJECTED vendors

    that have no open sourcing events, POs or invoices. Writes an audit entry before deletion.

    """

    if not can_operate_governance(actor):

        raise PermissionDenied("Only Procurement Executives/Managers can delete vendor records.")

    if vendor.status not in _DELETABLE_STATUSES:

        raise ValidationError(
            f"Only DRAFT or REJECTED vendors can be deleted. "
            f"'{vendor.vendor_number}' is currently {vendor.get_status_display()}."
        )

    # Block deletion if there are any linked POs or sourcing invitations

    from apps.orders.models import PurchaseOrder  # local import to avoid circular

    if PurchaseOrder.objects.filter(vendor=vendor).exists():

        raise ValidationError(
            f"Cannot delete '{vendor.vendor_number}': purchase orders are linked to this vendor."
        )

    if vendor.bid_invitations.exists():

        raise ValidationError(
            f"Cannot delete '{vendor.vendor_number}': sourcing invitations are linked to this vendor."
        )

    # Portal logins: users.vendor is SET_NULL, which would leave a live account with no vendor.

    # Deactivate (not delete) them; other records and the audit trail may reference these users.

    vendor_users = list(vendor.vendor_users.all())

    vendor_user_ids = [u.id for u in vendor_users]

    # Credential dispatch rows are PROTECT-ed evidence of emails sent to this (never-activated)

    # vendor; they are removed with it, with their count preserved in the audit entry below.

    dispatch_count = vendor.credential_dispatches.count()

    # Write audit log BEFORE deletion so the record is preserved

    create_audit_log_service(
        actor=actor,
        action=AuditLog.ACTION_DELETE,
        target_model="Vendor",
        target_object_id=str(vendor.id),
        previous_state={
            "vendor_number": vendor.vendor_number,
            "legal_name": vendor.legal_name,
            "status": vendor.status,
            "email": vendor.email,
        },
        new_state={
            "deleted": True,
            "credential_dispatches_removed": dispatch_count,
            "portal_users_deactivated": [u.email for u in vendor_users],
        },
    )

    # Delete dispatches and vendor first. If vendor.delete() raises ProtectedError the

    # entire @transaction.atomic block rolls back — portal users are never deactivated.

    vendor.credential_dispatches.all().delete()

    vendor.delete()

    # Only reached if deletion succeeded — now deactivate orphaned portal logins.

    if vendor_user_ids:

        User.objects.filter(id__in=vendor_user_ids).update(
            is_active=False, must_change_password=True
        )


@transaction.atomic
def submit_vendor_kyc_service(*, vendor: Vendor, user: User) -> Vendor:
    """

    Transitions Vendor state from DRAFT or CHANGES_REQUIRED to SUBMITTED.

    """

    if vendor.status not in (Vendor.STATUS_DRAFT, Vendor.STATUS_CHANGES_REQUIRED):

        raise ValidationError(
            f"Cannot submit vendor in status '{vendor.status}'. Must be DRAFT or CHANGES_REQUIRED."
        )

    if not vendor.documents.exists():

        raise ValidationError(
            "At least one KYC document must be uploaded before submitting registration."
        )

    previous_status = vendor.status

    vendor.status = Vendor.STATUS_SUBMITTED

    vendor.save(update_fields=["status", "updated_at"])

    AuditLog.objects.create(
        actor=user,
        action=AuditLog.ACTION_UPDATE,
        target_model="Vendor",
        target_object_id=str(vendor.id),
        previous_state={"status": previous_status},
        new_state={"status": vendor.status},
    )

    return vendor


@transaction.atomic
def start_kyc_review_service(*, vendor: Vendor, reviewer: User) -> Vendor:
    """

    Transitions Vendor state to KYC_REVIEW.

    """

    if vendor.status != Vendor.STATUS_SUBMITTED:

        raise ValidationError(
            f"Cannot start KYC review for vendor in status '{vendor.status}'. Must be SUBMITTED."
        )

    previous_status = vendor.status

    vendor.status = Vendor.STATUS_KYC_REVIEW

    vendor.save(update_fields=["status", "updated_at"])

    AuditLog.objects.create(
        actor=reviewer,
        action=AuditLog.ACTION_UPDATE,
        target_model="Vendor",
        target_object_id=str(vendor.id),
        previous_state={"status": previous_status},
        new_state={"status": vendor.status},
    )

    return vendor


KYC_DOC_REVIEWABLE_STATUSES = (Vendor.STATUS_SUBMITTED, Vendor.STATUS_KYC_REVIEW)


def _lock_reviewable_document(document: VendorDocument, reviewer: User) -> VendorDocument:
    """Row-locks the document and checks reviewer authority and vendor state."""

    from .permissions import can_review_kyc

    if not can_review_kyc(reviewer):

        raise PermissionDenied("Your role is not authorised to review KYC documents.")

    document = (
        VendorDocument.objects.select_for_update().select_related("vendor").get(pk=document.pk)
    )

    if document.review_status != VendorDocument.REVIEW_PENDING:

        raise ValidationError(
            f"Document has already been reviewed ({document.get_review_status_display()})."
        )

    return document


@transaction.atomic
def verify_vendor_document_decision_service(
    *,
    document: VendorDocument = None,
    document_id=None,
    reviewer: User,
    decision: str,
    notes: str = "",
    reviewer_notes: str = "",
) -> VendorDocument:
    """

    Records a document-level decision by Legal Manager or Super Admin:

    - VERIFY: Marks document verified and updates verification timestamp.

    - REJECT: Marks document rejected with reviewer comments.

    - REQUEST_CORRECTION: Marks document correction required with reviewer feedback.

    Appends to VendorDocumentReviewHistory and logs AuditLog.

    Re-evaluates vendor event eligibility if a mandatory document status changes.

    """

    if document is None:

        if document_id is None:

            raise ValidationError("Either document or document_id is required.")

        document = VendorDocument.objects.select_for_update().get(pk=document_id)

    document = _lock_reviewable_document(document, reviewer)

    if not can_legal_verify_vendor(reviewer) and not can_operate_governance(reviewer):

        raise PermissionDenied("You do not have permission to verify or review KYC documents.")

    resolved_notes = (notes or reviewer_notes or "").strip()

    valid_decisions = {
        "VERIFY": (VendorDocument.STATUS_VERIFIED, AuditLog.ACTION_VERIFY),
        "REJECT": (VendorDocument.STATUS_REJECTED, AuditLog.ACTION_REJECT),
        "REQUEST_CORRECTION": (VendorDocument.STATUS_CHANGES_REQUIRED, AuditLog.ACTION_UPDATE),
    }

    if decision not in valid_decisions:

        raise ValidationError(
            f"Invalid decision '{decision}'. Must be one of: {list(valid_decisions.keys())}"
        )

    if decision in ["REJECT", "REQUEST_CORRECTION"] and not resolved_notes:

        raise ValidationError(
            "Reviewer notes are mandatory when rejecting or requesting corrections on a document."
        )

    new_status, audit_action = valid_decisions[decision]

    previous_status = document.status

    previous_is_verified = document.is_verified

    previous_review_status = document.review_status

    now = timezone.now()

    document.status = new_status

    document.is_verified = bool(new_status == VendorDocument.STATUS_VERIFIED)

    document.verified_by = reviewer

    document.reviewed_at = now

    if decision == "VERIFY":

        document.verified_at = now

        document.review_status = VendorDocument.REVIEW_VERIFIED

    elif decision == "REJECT":

        document.review_status = VendorDocument.REVIEW_REJECTED

    else:  # REQUEST_CORRECTION

        document.review_status = VendorDocument.REVIEW_PENDING

    document.reviewer_notes = resolved_notes

    document.review_notes = resolved_notes

    document.save(
        update_fields=[
            "status",
            "is_verified",
            "verified_by",
            "verified_at",
            "reviewed_at",
            "review_status",
            "review_notes",
            "reviewer_notes",
            "review_notes",
            "review_status",
            "reviewed_at",
            "updated_at",
        ]
    )

    VendorDocumentReviewHistory.objects.create(
        document=document,
        reviewer=reviewer,
        action=decision,
        notes=resolved_notes,
        previous_status=previous_status,
        new_status=new_status,
    )

    create_audit_log_service(
        actor=reviewer,
        action=audit_action,
        target_model="VendorDocument",
        target_object_id=str(document.id),
        previous_state={
            "status": previous_status,
            "review_status": previous_review_status,
            "is_verified": previous_is_verified,
            "document_type": document.document_type,
            "vendor": document.vendor.legal_name,
        },
        new_state={
            "status": new_status,
            "review_status": document.review_status,
            "is_verified": document.is_verified,
            "decision": decision,
            "notes": resolved_notes,
            "vendor": document.vendor.legal_name,
        },
    )

    vendor = document.vendor

    eval_result = ProvisionalKYCPolicy.evaluate_vendor_kyc_compliance(vendor)

    if not eval_result["is_compliant"] and vendor.is_event_eligible:

        previous_eligibility = vendor.event_eligibility_status

        vendor.is_event_eligible = False

        vendor.event_eligibility_status = Vendor.ELIGIBILITY_INELIGIBLE

        vendor.save(update_fields=["is_event_eligible", "event_eligibility_status", "updated_at"])

        create_audit_log_service(
            actor=reviewer,
            action=AuditLog.ACTION_UPDATE,
            target_model="Vendor",
            target_object_id=str(vendor.id),
            previous_state={
                "is_event_eligible": True,
                "event_eligibility_status": previous_eligibility,
            },
            new_state={
                "is_event_eligible": False,
                "event_eligibility_status": Vendor.ELIGIBILITY_INELIGIBLE,
                "reason": f"Document compliance failure ({document.title} marked {new_status})",
            },
        )

    elif (
        eval_result["is_compliant"]
        and not vendor.is_event_eligible
        and vendor.status == Vendor.STATUS_ACTIVE
    ):
        # Only reinstate event eligibility for already-ACTIVE vendors;
        # pre-activation transitions must flow explicitly through
        # approve_vendor_service or legal_validate_vendor_credentials_service.
        previous_eligibility = vendor.event_eligibility_status
        vendor.is_event_eligible = True
        vendor.event_eligibility_status = Vendor.ELIGIBILITY_ELIGIBLE
        vendor.save(update_fields=["is_event_eligible", "event_eligibility_status", "updated_at"])

        create_audit_log_service(
            actor=reviewer,
            action=AuditLog.ACTION_UPDATE,
            target_model="Vendor",
            target_object_id=str(vendor.id),
            previous_state={
                "is_event_eligible": False,
                "event_eligibility_status": previous_eligibility,
            },
            new_state={
                "is_event_eligible": True,
                "event_eligibility_status": Vendor.ELIGIBILITY_ELIGIBLE,
                "reason": "All KYC compliance documents verified and valid; eligibility reinstated",
            },
        )

        notify_vendor_users(
            vendor=vendor,
            notification_type=Notification.TYPE_KYC_REQUEST,
            title="Event Participation Eligibility Restored",
            message=(
                f"All mandatory KYC documents for {vendor.legal_name} have been reviewed and verified. "
                "Your event participation eligibility has been restored."
            ),
            target_url="/vendor/documents/",
        )

        pe_user = vendor.created_by

        if pe_user and pe_user.is_active:

            notify_users(
                users=[pe_user],
                notification_type=Notification.TYPE_KYC_REQUEST,
                title=f"Vendor Reinstated: {vendor.legal_name} is Event-Eligible",
                message=(
                    f"Replacement/renewed KYC documents for vendor '{vendor.legal_name}' have been verified by Legal. "
                    "Event eligibility has been restored."
                ),
                target_url=f"/vendors/{vendor.id}/",
            )

    if decision in ["REJECT", "REQUEST_CORRECTION"]:

        notif_title = (
            f"KYC Document Rejected: {document.title}"
            if decision == "REJECT"
            else f"KYC Document Feedback: {document.title}"
        )

        notify_vendor_users(
            vendor=vendor,
            notification_type=Notification.TYPE_KYC_REQUEST,
            title=notif_title,
            message=(
                f"Document '{document.title}' ({document.get_document_type_display()}) status: "
                f"{document.get_status_display()}. Reviewer feedback: {document.reviewer_notes}. "
                "Please upload a corrected or replacement document in your vendor portal."
            ),
            target_url="/vendor/documents/",
        )

    return document


@transaction.atomic
def verify_vendor_document_service(
    *, document: VendorDocument, verifier: User, notes: str = ""
) -> VendorDocument:
    """Marks a KYC document as verified (delegates to verify_vendor_document_decision_service)."""

    if document.is_verified:

        raise ValidationError("Document is already verified.")

    return verify_vendor_document_decision_service(
        document=document,
        reviewer=verifier,
        decision="VERIFY",
        notes=notes or "Verified by governance reviewer.",
    )


@transaction.atomic
def reject_vendor_document_service(
    *, document: VendorDocument, reviewer: User, reason: str
) -> VendorDocument:
    """Rejects a pending KYC document with a mandatory reason (delegates to verify_vendor_document_decision_service)."""

    reason = (reason or "").strip()

    if not reason:

        raise ValidationError("A reason is required to reject a document.")

    return verify_vendor_document_decision_service(
        document=document,
        reviewer=reviewer,
        decision="REJECT",
        notes=reason,
    )


@transaction.atomic
def approve_vendor_service(*, vendor: Vendor, manager: User, notes: str = "") -> Vendor:
    """

    Activates a vendor (SUBMITTED / KYC_REVIEW -> ACTIVE). Only Procurement/Admin roles may

    activate, and only when every KYC gate passes (get_vendor_kyc_summary): documents present,

    mandatory types present, all current documents verified, none rejected or pending.

    The vendor row is locked so a replayed or concurrent approval cannot double-transition.

    """

    from .permissions import can_operate_governance
    from .selectors import get_vendor_kyc_summary

    if not can_operate_governance(manager):

        raise PermissionDenied("Your role is not authorised to activate vendors.")

    vendor = Vendor.objects.select_for_update().get(pk=vendor.pk)

    summary = get_vendor_kyc_summary(vendor)

    if vendor.status == Vendor.STATUS_ACTIVE:

        raise ValidationError("Vendor is already active.")

    if not summary["can_activate"]:

        raise ValidationError("Cannot activate vendor: " + " ".join(summary["blockers"]))

    previous_status = vendor.status

    vendor.status = Vendor.STATUS_ACTIVE

    vendor.status_notes = notes

    vendor.is_event_eligible = True

    vendor.event_eligibility_status = Vendor.ELIGIBILITY_ELIGIBLE

    vendor.save(
        update_fields=[
            "status",
            "status_notes",
            "is_event_eligible",
            "event_eligibility_status",
            "updated_at",
        ]
    )

    create_audit_log_service(
        actor=manager,
        action=AuditLog.ACTION_APPROVE,
        target_model="Vendor",
        target_object_id=vendor.id,
        previous_state={"status": previous_status},
        new_state={
            "status": vendor.status,
            "notes": notes,
            "documents_verified": summary["documents_verified"],
        },
    )

    notify_vendor_users(
        vendor=vendor,
        notification_type=Notification.TYPE_KYC_REQUEST,
        title="Your vendor account is now active",
        message=(notes or "KYC approved.")[:500],
        target_url="/vendor/",
    )

    return vendor


# (from_status, to_status) -> capability required. Anything not listed is an invalid transition.

VENDOR_GOVERNANCE_TRANSITIONS = {
    # Active & On Hold
    (Vendor.STATUS_ACTIVE, Vendor.STATUS_ON_HOLD): "operate",
    (Vendor.STATUS_ON_HOLD, Vendor.STATUS_ACTIVE): "operate",
    (Vendor.STATUS_ACTIVE, Vendor.STATUS_SUSPENDED): "suspend",
    (Vendor.STATUS_ON_HOLD, Vendor.STATUS_SUSPENDED): "suspend",
    # Suspended Transitions
    (Vendor.STATUS_SUSPENDED, Vendor.STATUS_ACTIVE): "suspend",
    (Vendor.STATUS_SUSPENDED, Vendor.STATUS_ON_HOLD): "suspend",
    # KYC Review & Changes Required
    (Vendor.STATUS_SUBMITTED, Vendor.STATUS_REJECTED): "operate",
    (Vendor.STATUS_KYC_REVIEW, Vendor.STATUS_REJECTED): "operate",
    (Vendor.STATUS_SUBMITTED, Vendor.STATUS_CHANGES_REQUIRED): "operate",
    (Vendor.STATUS_KYC_REVIEW, Vendor.STATUS_CHANGES_REQUIRED): "operate",
    (Vendor.STATUS_CHANGES_REQUIRED, Vendor.STATUS_REJECTED): "operate",
    # Manager Direct Suspension / Blacklist from any status
    (Vendor.STATUS_DRAFT, Vendor.STATUS_SUSPENDED): "suspend",
    (Vendor.STATUS_SUSPENDED, Vendor.STATUS_DRAFT): "suspend",
    (Vendor.STATUS_SUBMITTED, Vendor.STATUS_SUSPENDED): "suspend",
    (Vendor.STATUS_KYC_REVIEW, Vendor.STATUS_SUSPENDED): "suspend",
    (Vendor.STATUS_CHANGES_REQUIRED, Vendor.STATUS_SUSPENDED): "suspend",
    (Vendor.STATUS_REJECTED, Vendor.STATUS_SUSPENDED): "suspend",
}


def allowed_governance_transitions(vendor: Vendor, user: User) -> list:
    """Target statuses the given user may move this vendor to (drives the UI and the API)."""

    from .permissions import can_operate_governance, can_suspend_vendor

    checks = {"operate": can_operate_governance(user), "suspend": can_suspend_vendor(user)}

    return [
        to_status
        for (from_status, to_status), capability in VENDOR_GOVERNANCE_TRANSITIONS.items()
        if from_status == vendor.status and checks[capability]
    ]


@transaction.atomic
def set_vendor_status_governance_service(
    *, vendor: Vendor, actor: User, new_status: str, notes: str
) -> Vendor:
    """

    Governance status change (hold / release / suspend / reinstate / reject) through the

    VENDOR_GOVERNANCE_TRANSITIONS table. Records the vendor's open sourcing/PO exposure in the

    audit trail. Open transactions are NOT auto-cancelled (OPEN DECISION, ASSUMP-009); a

    suspended vendor is blocked from new invitations, bids, awards and POs by those services.

    """

    from .permissions import can_operate_governance, can_suspend_vendor
    from .selectors import get_vendor_open_transactions

    Vendor.objects.select_for_update().filter(pk=vendor.pk).first()

    vendor.refresh_from_db()

    if vendor.status == new_status:

        if (notes or "").strip():

            vendor.status_notes = notes.strip()

            vendor.save(update_fields=["status_notes", "updated_at"])

        return vendor

    capability = VENDOR_GOVERNANCE_TRANSITIONS.get((vendor.status, new_status))

    if capability is None:

        raise ValidationError(f"Invalid vendor status transition {vendor.status} -> {new_status}.")

    if new_status == Vendor.STATUS_CHANGES_REQUIRED:

        from .permissions import can_review_kyc

        allowed = can_review_kyc(actor)

    else:

        allowed = (
            can_suspend_vendor(actor) if capability == "suspend" else can_operate_governance(actor)
        )

    if not allowed:

        raise PermissionDenied(
            "Your role is not authorised to perform this vendor governance action."
        )

    if not (notes or "").strip():

        raise ValidationError("A governance reason / note is required.")

    exposure = get_vendor_open_transactions(vendor)["summary"]

    previous_status = vendor.status

    vendor.status = new_status

    vendor.status_notes = notes.strip()

    if new_status == Vendor.STATUS_SUSPENDED:
        vendor.is_event_eligible = False
        vendor.event_eligibility_status = Vendor.ELIGIBILITY_SUSPENDED
        # Revoke open, unresponded event invitations upon suspension
        try:
            from apps.sourcing.models import BidInvite, SourcingEvent

            BidInvite.objects.filter(
                vendor=vendor,
                event__status__in=[
                    SourcingEvent.STATUS_DRAFT,
                    SourcingEvent.STATUS_PUBLISHED,
                    SourcingEvent.STATUS_BID_WINDOW,
                ],
                is_responded=False,
            ).delete()
        except Exception:
            pass
    elif new_status in (
        Vendor.STATUS_ON_HOLD,
        Vendor.STATUS_REJECTED,
        Vendor.STATUS_CHANGES_REQUIRED,
    ):
        vendor.is_event_eligible = False
        vendor.event_eligibility_status = Vendor.ELIGIBILITY_INELIGIBLE
    elif new_status == Vendor.STATUS_ACTIVE:
        if not vendor.documents.exists():
            vendor.is_event_eligible = True
            vendor.event_eligibility_status = Vendor.ELIGIBILITY_ELIGIBLE
        else:
            eval_result = ProvisionalKYCPolicy.evaluate_vendor_kyc_compliance(vendor)
            if eval_result.get("is_compliant", False):
                vendor.is_event_eligible = True
                vendor.event_eligibility_status = Vendor.ELIGIBILITY_ELIGIBLE

    vendor.save(
        update_fields=[
            "status",
            "status_notes",
            "is_event_eligible",
            "event_eligibility_status",
            "updated_at",
        ]
    )

    create_audit_log_service(
        actor=actor,
        action=(
            AuditLog.ACTION_APPROVE
            if (
                new_status == Vendor.STATUS_ACTIVE
                and previous_status
                in [
                    Vendor.STATUS_SUBMITTED,
                    Vendor.STATUS_KYC_REVIEW,
                    Vendor.STATUS_CHANGES_REQUIRED,
                ]
            )
            else (
                AuditLog.ACTION_REJECT
                if new_status == Vendor.STATUS_REJECTED
                else AuditLog.ACTION_UPDATE
            )
        ),
        target_model="Vendor",
        target_object_id=str(vendor.id),
        previous_state={"status": previous_status},
        new_state={
            "status": vendor.status,
            "notes": vendor.status_notes,
            "open_transactions_at_change": exposure,
        },
    )

    notify_vendor_users(
        vendor=vendor,
        notification_type=Notification.TYPE_KYC_REQUEST,
        title=f"Vendor status changed to {vendor.get_status_display()}",
        message=vendor.status_notes[:500],
        target_url="/vendor/profile/",
    )

    return vendor


@transaction.atomic
def record_vendor_risk_assessment_service(
    *, vendor: Vendor, assessor: User, risk_level: str, risk_flags: list, notes: str
) -> VendorRiskRecord:
    """Appends a new risk assessment (risk history is never overwritten)."""

    from .permissions import can_operate_governance

    if not can_operate_governance(assessor):

        raise PermissionDenied("Your role is not authorised to record vendor risk assessments.")

    valid_levels = {code for code, _ in VendorRiskRecord.RISK_CHOICES}

    if risk_level not in valid_levels:

        raise ValidationError(f"Invalid risk level '{risk_level}'.")

    valid_flags = {code for code, _ in VendorRiskRecord.RISK_FLAG_CHOICES}

    risk_flags = list(dict.fromkeys(risk_flags or []))

    unknown = [f for f in risk_flags if f not in valid_flags]

    if unknown:

        raise ValidationError(f"Unknown risk flag(s): {', '.join(unknown)}.")

    if not (notes or "").strip():

        raise ValidationError("Assessment notes are required.")

    previous = vendor.risk_records.order_by("-created_at").first()

    record = VendorRiskRecord.objects.create(
        vendor=vendor,
        risk_level=risk_level,
        risk_flags=risk_flags,
        assessment_notes=notes.strip(),
        assessed_by=assessor,
        created_by=assessor,
    )

    if previous and record.created_at <= previous.created_at:

        VendorRiskRecord.objects.filter(pk=record.pk).update(
            created_at=previous.created_at + timedelta(milliseconds=10)
        )

        record.refresh_from_db()

    create_audit_log_service(
        actor=assessor,
        action=AuditLog.ACTION_CREATE,
        target_model="VendorRiskRecord",
        target_object_id=record.id,
        previous_state=(
            {"risk_level": previous.risk_level, "risk_flags": previous.risk_flags}
            if previous
            else None
        ),
        new_state={
            "vendor": vendor.legal_name,
            "risk_level": record.risk_level,
            "risk_flags": record.risk_flags,
        },
    )

    return record


@transaction.atomic
def update_vendor_profile_service(
    *,
    vendor: Vendor,
    user: User,
    data: dict,
) -> Vendor:
    """

    Vendor self-service profile update: updates trade name, address, phone, banking info, and tax fields.

    Legal name, TIN, vendor number, and category are locked and require governance approval.

    """

    if vendor.status == Vendor.STATUS_SUSPENDED:

        raise ValidationError(
            f"Vendor '{vendor.legal_name}' is suspended. Self-service updates are frozen."
        )

    previous_state = {
        "trade_name": vendor.trade_name,
        "address": vendor.address,
        "phone": vendor.phone,
        "bank_name": vendor.bank_name,
        "bank_account_number": vendor.bank_account_number,
        "bank_routing_code": vendor.bank_routing_code,
        "pan_number": vendor.pan_number,
        "gstin": vendor.gstin,
    }

    update_fields = ["updated_at"]

    if "trade_name" in data:

        vendor.trade_name = data["trade_name"]

        update_fields.append("trade_name")

    if "address" in data:

        vendor.address = data["address"]

        update_fields.append("address")

    if "phone" in data:

        vendor.phone = data["phone"]

        update_fields.append("phone")

    if "bank_name" in data:

        vendor.bank_name = data["bank_name"]

        update_fields.append("bank_name")

    if "bank_account_number" in data:

        vendor.bank_account_number = data["bank_account_number"]

        update_fields.append("bank_account_number")

    if "bank_routing_code" in data:

        vendor.bank_routing_code = data["bank_routing_code"]

        update_fields.append("bank_routing_code")

    if "pan_number" in data or "gstin" in data:

        new_pan = normalize_tax_identifier(data.get("pan_number", vendor.pan_number))

        new_gstin = normalize_tax_identifier(data.get("gstin", vendor.gstin))

        if new_pan:

            validate_pan_number(new_pan)

        if new_gstin:

            validate_gstin(new_gstin)

        if new_pan and new_gstin:

            validate_pan_gstin_consistency(new_pan, new_gstin)

        if "pan_number" in data:

            vendor.pan_number = new_pan

            update_fields.append("pan_number")

        if "gstin" in data:

            vendor.gstin = new_gstin

            update_fields.append("gstin")

    vendor.save(update_fields=list(set(update_fields)))

    AuditLog.objects.create(
        actor=user,
        action=AuditLog.ACTION_UPDATE,
        target_model="Vendor",
        target_object_id=str(vendor.id),
        previous_state=previous_state,
        new_state={
            "trade_name": vendor.trade_name,
            "address": vendor.address,
            "phone": vendor.phone,
            "bank_name": vendor.bank_name,
            "bank_account_number": vendor.bank_account_number,
            "bank_routing_code": vendor.bank_routing_code,
            "pan_number": vendor.pan_number,
            "gstin": vendor.gstin,
        },
    )

    return vendor


MAX_VENDOR_DOCUMENT_COUNT = 25

MAX_VENDOR_STORAGE_BYTES = 50 * 1024 * 1024  # 50MB


@transaction.atomic
def upload_vendor_document_service(
    *,
    vendor: Vendor,
    user: User,
    file,
    document_type: str,
    title: str = "",
    expiry_date=None,
    replaces_document: VendorDocument = None,
    replaces_document_id=None,
) -> VendorDocument:
    """

    Uploads a KYC or compliance document for a vendor with:

    1. Upload rate limiting per user/vendor.

    2. Document type choice validation.

    3. File validation (0-byte rejection, size limit, extension & magic-byte check).

    4. Concurrency-safe per-vendor document count quota (max 25).

    5. Concurrency-safe per-vendor total storage quota (max 50MB).

    6. Links replaces_document if specified (or automatically associates prior document of same type).

    7. Calculates document version. Never auto-verifies on upload.

    """

    # 1. Rate limiting

    rate_limit_key = f"user_{user.pk}" if (user and user.pk) else f"vendor_{vendor.pk}"

    check_upload_rate_limit(rate_limit_key, max_requests=10, window_seconds=60)

    # 2. Document type validation

    if document_type not in dict(VendorDocument.DOC_TYPE_CHOICES):

        raise ValidationError(f"Invalid document type '{document_type}'.")

    # 3. File content & format validation

    validate_file_upload(file)

    # 4. Concurrency-safe quota enforcement via select_for_update()

    locked_vendor = Vendor.objects.select_for_update().get(pk=vendor.pk)

    existing_docs = list(locked_vendor.documents.all())

    if len(existing_docs) >= MAX_VENDOR_DOCUMENT_COUNT:

        raise ValidationError(
            f"Maximum document quota reached ({MAX_VENDOR_DOCUMENT_COUNT} documents). "
            "Please remove obsolete documents or contact procurement."
        )

    current_storage = 0
    for d in existing_docs:
        if d.file:
            try:
                current_storage += d.file.size
            except (FileNotFoundError, OSError, ValueError):
                pass

    incoming_size = getattr(file, "size", 0) or 0

    if current_storage + incoming_size > MAX_VENDOR_STORAGE_BYTES:

        max_mb = MAX_VENDOR_STORAGE_BYTES // (1024 * 1024)

        raise ValidationError(
            f"Vendor storage quota exceeded (maximum {max_mb}MB across all KYC documents). "
            "Please contact procurement if you require additional quota."
        )

    if not title or not title.strip():

        title = getattr(file, "name", "Vendor Document")

    if not replaces_document and replaces_document_id:

        replaces_document = VendorDocument.objects.filter(
            pk=replaces_document_id, vendor=vendor
        ).first()

    if not replaces_document:

        replaces_document = (
            VendorDocument.objects.filter(vendor=vendor, document_type=document_type)
            .order_by("-created_at")
            .first()
        )

    version = 1

    if replaces_document:

        version = (replaces_document.version or 1) + 1

    doc = VendorDocument.objects.create(
        vendor=locked_vendor,
        document_type=document_type,
        title=title.strip(),
        file=file,
        expiry_date=expiry_date,
        status=VendorDocument.STATUS_PENDING,
        is_verified=False,
        version=version,
        replaces_document=replaces_document,
    )

    AuditLog.objects.create(
        actor=user,
        action=AuditLog.ACTION_CREATE,
        target_model="VendorDocument",
        target_object_id=str(doc.id),
        new_state={
            "vendor": locked_vendor.legal_name,
            "document_type": doc.document_type,
            "title": doc.title,
            "version": version,
            "replaces_document_id": str(replaces_document.id) if replaces_document else None,
        },
    )

    return doc


CREDENTIAL_ISSUE_BLOCKED = {Vendor.STATUS_SUSPENDED, Vendor.STATUS_REJECTED}


def _generate_temporary_password(length: int = 14) -> str:

    alphabet = string.ascii_letters + string.digits

    while True:

        pwd = "".join(secrets.choice(alphabet) for _ in range(length))

        if (
            any(c.islower() for c in pwd)
            and any(c.isupper() for c in pwd)
            and any(c.isdigit() for c in pwd)
        ):

            return pwd


def _credentials_email_body(*, vendor: Vendor, email: str, password: str) -> str:

    links = "\n".join(f"  - {url}" for url in settings.VENDOR_PORTAL_LOGIN_URLS)

    lines = [
        f"Dear {vendor.legal_name},",
        "",
        "You have been registered as a supplier on ProcureSphere 360.",
        "",
        f"Vendor number: {vendor.vendor_number}",
        f"Login ID: {email}",
        f"Temporary password: {password}",
        "",
        "Sign in here:",
        links,
        "",
        "You will be asked to set your own password at first login. After that, complete",
        "your KYC details and upload the requested documents for review.",
        "",
        "If you did not expect this email, please ignore it and contact the procurement team.",
    ]

    return "\n".join(lines) + "\n"


def is_transient_error(exc: Exception) -> bool:
    """Classifies whether an email delivery failure is transient (retriable)."""
    if isinstance(
        exc, (socket.timeout, TimeoutError, ConnectionResetError, ConnectionRefusedError)
    ):
        return True
    if requests is not None:
        if isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
            return True
        if isinstance(exc, requests.exceptions.HTTPError):
            status_code = getattr(getattr(exc, "response", None), "status_code", 0)
            if status_code in (429, 500, 502, 503, 504):
                return True
            if 400 <= status_code < 500:
                return False
    if isinstance(exc, (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected)):
        return True
    if isinstance(exc, smtplib.SMTPResponseException):
        if 400 <= exc.smtp_code < 500:
            return True
        if exc.smtp_code >= 500:
            return False

    err_str = str(exc).lower()
    permanent_patterns = [
        "invalid",
        "syntax error",
        "bad request",
        "400",
        "401",
        "403",
        "404",
        "no such user",
        "mailbox unavailable",
        "550",
        "authentication failed",
        "not allowed",
        "permanent rejection",
    ]
    for pp in permanent_patterns:
        if pp in err_str:
            return False
    transient_patterns = [
        "timeout",
        "timed out",
        "connection reset",
        "connection refused",
        "rate limit",
        "too many requests",
        "429",
        "500",
        "502",
        "503",
        "504",
        "smtp down",
        "temporary",
        "service unavailable",
        "try again",
        "connection lost",
        "broken pipe",
    ]
    for tp in transient_patterns:
        if tp in err_str:
            return True
    if isinstance(exc, OSError):
        return True
    return False


def _dispatch_credential_email_attempt(
    *,
    vendor: Vendor,
    email: str,
    password: str,
    subject: str,
    text_body: str,
    html_body: str,
):
    """Executes a single email delivery attempt via Brevo REST API or Django email backend."""
    api_key = getattr(settings, "BREVO_API_KEY", "")
    if api_key.startswith("xkeysib-"):
        if requests is None:
            raise RuntimeError("requests library is required for Brevo API integration.")
        sender_name = getattr(settings, "BREVO_SENDER_NAME", "ProcureSphere 360")
        sender_email = getattr(settings, "BREVO_SENDER_EMAIL", settings.DEFAULT_FROM_EMAIL)
        payload = {
            "sender": {
                "name": sender_name,
                "email": sender_email,
            },
            "to": [{"email": email}],
            "subject": subject,
            "htmlContent": html_body,
            "textContent": text_body,
        }
        response = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            json=payload,
            headers={
                "api-key": api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=30,
        )
        if not response.ok:
            if response.status_code == 429:
                raise RuntimeError(
                    f"Brevo API rate limit exceeded ({response.status_code}): {response.text[:250]}"
                )
            elif response.status_code >= 500:
                raise RuntimeError(
                    f"Brevo API temporary server error ({response.status_code}): {response.text[:250]}"
                )
            else:
                raise RuntimeError(f"Brevo API error {response.status_code}: {response.text[:250]}")
    else:
        send_mail(
            subject=subject,
            message=text_body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[email],
            html_message=html_body,
            fail_silently=False,
        )


def issue_vendor_credentials_service(
    *,
    vendor: Vendor,
    issued_by: User,
    auto_activate: bool = False,
    force: bool = False,
    idempotency_key: Optional[str] = None,
    max_retries: int = 3,
) -> VendorCredentialDispatch:
    """
    Creates (or resets) the vendor's portal login with a temporary password and emails the
    credentials plus portal login link(s) to the vendor's registered email.

    The vendor's portal user account is activated immediately (is_active=True) so newly created vendors
    can log in immediately using the credentials sent to their registered email, set their password,
    and access the Vendor Dashboard to submit KYC and profile details without waiting for Legal Manager approval.

    The credential dispatch is placed in the Legal Manager's verification queue (legal_verification_status=PENDING)
    to preserve independent legal compliance review. Upon Legal Manager verification and approval, the vendor
    status transitions to ACTIVE and becomes eligible for sourcing events.

    The password exists only in memory for the email; it is never stored or audited.
    Raises ValidationError on rule violations or if the email could not be delivered
    (the dispatch is recorded as FAILED so the executive can retry).

    Enhanced with:
    - Bounded exponential backoff retry for transient network/provider errors (max 3 retries).
    - Status tracking across PENDING -> RETRYING -> SENT -> DELIVERED / FAILED.
    - Fast failure for permanently invalid recipient email addresses (no infinite retries).
    - Idempotency and duplicate prevention for confirmed DELIVERED dispatches.
    - Comprehensive AuditLog recording of failures and retries.
    """
    if not can_operate_governance(issued_by):
        raise PermissionDenied("Only Procurement Executives/Managers can issue vendor credentials.")
    if vendor.status in CREDENTIAL_ISSUE_BLOCKED:
        raise ValidationError(
            f"Credentials cannot be issued to a {vendor.get_status_display()} vendor."
        )

    # 1. Idempotency Check: if idempotency key was supplied and cached, return previous result
    if idempotency_key:
        cached_id = cache.get(f"vcd_idempotency_{idempotency_key}")
        if cached_id:
            cached_dispatch = VendorCredentialDispatch.objects.filter(id=cached_id).first()
            if cached_dispatch:
                logger.info(
                    "Idempotent credential dispatch request satisfied for key %s", idempotency_key
                )
                return cached_dispatch

    # 2. Duplicate Prevention: Check in-flight retries
    active_in_flight = VendorCredentialDispatch.objects.filter(
        vendor=vendor, status=VendorCredentialDispatch.STATUS_RETRYING
    ).first()
    if active_in_flight:
        raise ValidationError(
            f"Credential delivery is currently in progress (retrying) for vendor {vendor.vendor_number}."
        )

    # 3. Duplicate Prevention: If already delivered and not forced, prevent duplicate email
    if not force:
        delivered_dispatch = VendorCredentialDispatch.objects.filter(
            vendor=vendor, status=VendorCredentialDispatch.STATUS_DELIVERED
        ).first()
        if delivered_dispatch:
            raise ValidationError(
                f"Portal credentials have already been delivered to {delivered_dispatch.sent_to}. "
                "Use force=True to reset credentials and resend."
            )

    email = User.objects.normalize_email((vendor.email or "").strip())
    if not email:
        raise ValidationError(
            f"Vendor {vendor.vendor_number} has no email address. Add one (Edit info) before issuing credentials."
        )

    legal_status = (
        VendorCredentialDispatch.LEGAL_STATUS_APPROVED
        if auto_activate
        else VendorCredentialDispatch.LEGAL_STATUS_PENDING
    )

    # 4. Permanent Email Syntax Validation:
    try:
        validate_email(email)
    except ValidationError as val_err:
        logger.error("Invalid email syntax for vendor %s: %s", vendor.vendor_number, email)
        with transaction.atomic():
            user = User.objects.filter(vendor=vendor).first()
            if not user:
                role = Role.objects.get(code=Role.VENDOR_USER)
                user = User.objects.create_user(
                    email or f"invalid_{vendor.vendor_number}@vendor.invalid",
                    _generate_temporary_password(),
                    role=role,
                    vendor=vendor,
                    must_change_password=True,
                    is_active=True,
                )
            dispatch = VendorCredentialDispatch.objects.create(
                vendor=vendor,
                user=user,
                sent_to=email,
                created_by=issued_by,
                status=VendorCredentialDispatch.STATUS_FAILED,
                error=f"Permanent error: Invalid recipient email address syntax '{email}'",
                legal_verification_status=legal_status,
                legal_verified_by=issued_by if auto_activate else None,
                legal_verified_at=timezone.now() if auto_activate else None,
            )
            create_audit_log_service(
                actor=issued_by,
                action=AuditLog.ACTION_UPDATE,
                target_model="VendorCredentialDispatch",
                target_object_id=str(dispatch.id),
                new_state={
                    "event": "credential_delivery_failed",
                    "status": VendorCredentialDispatch.STATUS_FAILED,
                    "vendor_number": vendor.vendor_number,
                    "login_id": email,
                    "error": dispatch.error,
                    "attempts": 0,
                },
            )
        raise ValidationError(
            f"Invalid recipient email address format: '{email}'. Delivery aborted without retrying."
        ) from val_err

    # 5. User Account Setup & Initial Dispatch Record
    password = _generate_temporary_password()

    with transaction.atomic():
        existing = User.objects.select_for_update().filter(email__iexact=email).first()
        if existing and existing.vendor_id != vendor.id:
            raise ValidationError(f"A different account already uses {email}.")
        role = Role.objects.get(code=Role.VENDOR_USER)
        if existing:
            existing.set_password(password)
            existing.must_change_password = True
            existing.is_active = True
            existing.save(update_fields=["password", "must_change_password", "is_active"])
            user, action = existing, "credentials_reset"
        else:
            user = User.objects.create_user(
                email,
                password,
                role=role,
                vendor=vendor,
                must_change_password=True,
                is_active=True,
            )
            action = "credentials_created"

        dispatch = VendorCredentialDispatch.objects.create(
            vendor=vendor,
            user=user,
            sent_to=email,
            created_by=issued_by,
            status=VendorCredentialDispatch.STATUS_PENDING,
            legal_verification_status=legal_status,
            legal_verified_by=issued_by if auto_activate else None,
            legal_verified_at=timezone.now() if auto_activate else None,
        )
        create_audit_log_service(
            actor=issued_by,
            action=AuditLog.ACTION_UPDATE,
            target_model="Vendor",
            target_object_id=str(vendor.id),
            new_state={
                "event": action,
                "login_id": email,
                "vendor_number": vendor.vendor_number,
                "legal_verification_status": legal_status,
                "user_active": True,
            },
        )

    # 6. Prepare Email Bodies
    subject = f"ProcureSphere 360 - Your Supplier Portal Access ({vendor.vendor_number})"
    text_body = _credentials_email_body(vendor=vendor, email=email, password=password)
    html_body = build_credentials_html(
        vendor_name=vendor.legal_name,
        vendor_number=vendor.vendor_number,
        email=email,
        password=password,
    )

    # 7. Bounded Retry Execution with Exponential Backoff
    max_attempts = getattr(settings, "VENDOR_EMAIL_MAX_RETRIES", max_retries or 3)
    backoff_base = getattr(settings, "VENDOR_EMAIL_BACKOFF_BASE", 0.5)
    if getattr(settings, "EMAIL_BACKEND", "").endswith("locmem.EmailBackend"):
        backoff_base = 0.001

    last_error = None
    attempt_history = []
    success = False

    for attempt in range(1, max_attempts + 1):
        if attempt > 1:
            dispatch.status = VendorCredentialDispatch.STATUS_RETRYING
            dispatch.error = f"Retrying attempt {attempt}/{max_attempts} after error: {last_error}"[
                :500
            ]
            dispatch.save(update_fields=["status", "error", "updated_at"])
            delay = backoff_base * (2 ** (attempt - 2))
            if delay > 0:
                time.sleep(delay)

        try:
            _dispatch_credential_email_attempt(
                vendor=vendor,
                email=email,
                password=password,
                subject=subject,
                text_body=text_body,
                html_body=html_body,
            )
            success = True
            break
        except Exception as exc:
            last_error = exc
            attempt_history.append(f"Attempt {attempt}: {str(exc)[:200]}")
            logger.warning(
                "Vendor credential email attempt %d/%d failed for %s: %s",
                attempt,
                max_attempts,
                vendor.vendor_number,
                exc,
            )
            if not is_transient_error(exc):
                logger.error("Permanent error encountered on attempt %d: %s", attempt, exc)
                break

    if success:
        dispatch.status = VendorCredentialDispatch.STATUS_SENT
        dispatch.sent_at = timezone.now()
        dispatch.error = ""
        dispatch.save(update_fields=["status", "sent_at", "error", "updated_at"])
        if idempotency_key:
            cache.set(f"vcd_idempotency_{idempotency_key}", str(dispatch.id), timeout=300)
        create_audit_log_service(
            actor=issued_by,
            action=AuditLog.ACTION_UPDATE,
            target_model="VendorCredentialDispatch",
            target_object_id=str(dispatch.id),
            new_state={
                "event": "credential_dispatched",
                "status": VendorCredentialDispatch.STATUS_SENT,
                "vendor_number": vendor.vendor_number,
                "sent_to": email,
                "attempts": len(attempt_history) + 1,
            },
        )
        return dispatch
    else:
        dispatch.status = VendorCredentialDispatch.STATUS_FAILED
        dispatch.error = (
            " | ".join(attempt_history)[-500:] if attempt_history else str(last_error)[:500]
        )
        dispatch.save(update_fields=["status", "error", "updated_at"])
        create_audit_log_service(
            actor=issued_by,
            action=AuditLog.ACTION_UPDATE,
            target_model="VendorCredentialDispatch",
            target_object_id=str(dispatch.id),
            new_state={
                "event": "credential_delivery_failed",
                "status": VendorCredentialDispatch.STATUS_FAILED,
                "vendor_number": vendor.vendor_number,
                "sent_to": email,
                "error": dispatch.error,
                "attempts": len(attempt_history),
            },
        )
        raise ValidationError(
            f"Account created but the email to {email} could not be sent. "
            f"Use Resend to retry. Reason: {last_error}"
        ) from last_error


def process_brevo_webhook_event_service(
    event_data: dict,
) -> tuple[bool, str, Optional[VendorCredentialDispatch]]:
    """
    Processes transactional email webhook callbacks from Brevo (Sendinblue).
    Updates VendorCredentialDispatch status to DELIVERED or FAILED based on delivery event.
    """
    if not isinstance(event_data, dict):
        return False, "Invalid payload format; expected JSON object", None

    event = str(event_data.get("event") or "").strip().lower()
    email = str(event_data.get("email") or "").strip().lower()
    reason = str(
        event_data.get("reason") or event_data.get("description") or event_data.get("diag") or ""
    ).strip()

    if not email:
        return False, "Missing 'email' field in webhook payload", None

    if not event:
        return False, "Missing 'event' field in webhook payload", None

    dispatch = (
        VendorCredentialDispatch.objects.filter(sent_to__iexact=email)
        .order_by("-created_at")
        .first()
    )
    if not dispatch:
        logger.info("No VendorCredentialDispatch found for webhook email: %s", email)
        return False, f"No dispatch found for {email}", None

    previous_status = dispatch.status

    if event in ("delivered", "opened", "click"):
        if dispatch.status != VendorCredentialDispatch.STATUS_DELIVERED:
            dispatch.status = VendorCredentialDispatch.STATUS_DELIVERED
            dispatch.save(update_fields=["status", "updated_at"])
            create_audit_log_service(
                actor=dispatch.created_by or dispatch.user,
                action=AuditLog.ACTION_UPDATE,
                target_model="VendorCredentialDispatch",
                target_object_id=str(dispatch.id),
                new_state={
                    "event": "credential_delivered",
                    "status": VendorCredentialDispatch.STATUS_DELIVERED,
                    "previous_status": previous_status,
                    "sent_to": email,
                    "vendor_number": dispatch.vendor.vendor_number,
                    "provider_event": event,
                },
            )
            logger.info(
                "Vendor credential delivery confirmed for %s (dispatch %s)", email, dispatch.id
            )
        return True, "Delivered", dispatch

    elif event in (
        "hard_bounce",
        "soft_bounce",
        "blocked",
        "spam",
        "invalid_email",
        "error",
        "deferred",
    ):
        dispatch.status = VendorCredentialDispatch.STATUS_FAILED
        dispatch.error = f"Provider event: {event}. Reason: {reason or 'undelivered'}"[:500]
        dispatch.save(update_fields=["status", "error", "updated_at"])
        create_audit_log_service(
            actor=dispatch.created_by or dispatch.user,
            action=AuditLog.ACTION_UPDATE,
            target_model="VendorCredentialDispatch",
            target_object_id=str(dispatch.id),
            new_state={
                "event": "credential_provider_bounce",
                "status": VendorCredentialDispatch.STATUS_FAILED,
                "previous_status": previous_status,
                "sent_to": email,
                "vendor_number": dispatch.vendor.vendor_number,
                "provider_event": event,
                "reason": reason,
            },
        )
        logger.warning(
            "Vendor credential email bounced/failed for %s (event: %s, reason: %s)",
            email,
            event,
            reason,
        )
        return True, f"Status updated to FAILED ({event})", dispatch

    return False, f"Unhandled webhook event: {event}", dispatch


@transaction.atomic
def legal_validate_vendor_credentials_service(
    *, dispatch_id: str | uuid.UUID, legal_user: User, notes: str = ""
) -> VendorCredentialDispatch:
    """

    Validates and approves the vendor credentials dispatch as Legal Manager.

    Activates the vendor's user account, marks vendor as ACTIVE and EVENT ELIGIBLE.

    Verifies valid unverified KYC documents with audit records.

    Dispatches notifications to both Vendor and registering Procurement Executive.

    Records an immutable AuditLog entry.

    """

    if not can_legal_verify_vendor(legal_user):

        raise PermissionDenied(
            "Permission Denied: Only Legal Managers and Super Admins can verify and approve vendor portal credentials."
        )

    dispatch = (
        VendorCredentialDispatch.objects.select_for_update()
        .select_related("vendor", "user")
        .filter(pk=dispatch_id)
        .first()
    )

    if not dispatch:
        dispatch = (
            VendorCredentialDispatch.objects.select_for_update()
            .select_related("vendor", "user")
            .filter(vendor_id=dispatch_id)
            .order_by("-created_at")
            .first()
        )
    if not dispatch:
        target_vendor = Vendor.objects.select_for_update().filter(pk=dispatch_id).first()
        if not target_vendor:
            raise ValidationError("Vendor credential dispatch or vendor record not found.")
        target_user = User.objects.filter(vendor=target_vendor).first()
        dispatch = VendorCredentialDispatch.objects.create(
            vendor=target_vendor,
            user=target_user,
            sent_to=target_vendor.email or "",
            created_by=legal_user,
            legal_verification_status=VendorCredentialDispatch.LEGAL_STATUS_PENDING,
        )

    if dispatch.legal_verification_status not in [
        VendorCredentialDispatch.LEGAL_STATUS_PENDING,
        "DOCUMENTS_PENDING",
    ] and (dispatch.vendor.status == Vendor.STATUS_ACTIVE and dispatch.vendor.is_event_eligible):
        raise ValidationError(
            f"Only pending credential dispatches can be approved. Current status: {dispatch.legal_verification_status}."
        )
    vendor = dispatch.vendor

    user = dispatch.user

    if vendor.status in CREDENTIAL_ISSUE_BLOCKED or vendor.status in [
        Vendor.STATUS_SUSPENDED,
        Vendor.STATUS_REJECTED,
        Vendor.STATUS_ON_HOLD,
    ]:

        raise ValidationError(
            f"Cannot approve credentials for a {vendor.get_status_display()} vendor."
        )

    eval_result = ProvisionalKYCPolicy.evaluate_vendor_kyc_compliance(vendor)

    if not eval_result["is_compliant"]:

        reasons = []

        if eval_result.get("missing_mandatory_types"):

            reasons.append(
                f"Missing mandatory documents: {', '.join(eval_result['missing_mandatory_types'])}"
            )

        if eval_result.get("unverified_mandatory_types"):

            reasons.append(
                f"Unverified mandatory documents: {', '.join(eval_result['unverified_mandatory_types'])}"
            )

        if eval_result.get("expired_documents_count"):

            reasons.append(f"{eval_result['expired_documents_count']} document(s) expired")

        if eval_result.get("rejected_count"):

            reasons.append(f"{eval_result['rejected_count']} document(s) rejected")

        if eval_result.get("action_required_count"):

            reasons.append(f"{eval_result['action_required_count']} document(s) require changes")

        detail = "; ".join(reasons) if reasons else "Mandatory compliance criteria not met."

        raise ValidationError(
            f"Cannot approve vendor credentials: KYC compliance requirements not met. {detail}"
        )

    previous_dispatch_status = dispatch.legal_verification_status

    # Update dispatch verification record

    dispatch.legal_verification_status = VendorCredentialDispatch.LEGAL_STATUS_APPROVED

    dispatch.legal_verified_by = legal_user

    dispatch.legal_verified_at = timezone.now()

    dispatch.legal_notes = (notes or "").strip()

    dispatch.save(
        update_fields=[
            "legal_verification_status",
            "legal_verified_by",
            "legal_verified_at",
            "legal_notes",
            "updated_at",
        ]
    )

    # Activate User

    if user:

        user.is_active = True

        user.save(update_fields=["is_active"])

    # Transition vendor to ACTIVE and ELIGIBLE if not suspended/blocked

    previous_vendor_status = vendor.status

    if vendor.status in [
        Vendor.STATUS_DRAFT,
        Vendor.STATUS_SUBMITTED,
        Vendor.STATUS_KYC_REVIEW,
        Vendor.STATUS_CHANGES_REQUIRED,
    ]:

        vendor.status = Vendor.STATUS_ACTIVE

        if notes:

            vendor.status_notes = notes.strip()

    vendor.is_event_eligible = True

    vendor.event_eligibility_status = Vendor.ELIGIBILITY_ELIGIBLE

    vendor.legal_approved_by = legal_user

    vendor.legal_approved_at = timezone.now()

    if notes:

        vendor.legal_approval_notes = notes.strip()

    vendor.save(
        update_fields=[
            "status",
            "status_notes",
            "is_event_eligible",
            "event_eligibility_status",
            "legal_approved_by",
            "legal_approved_at",
            "legal_approval_notes",
            "updated_at",
        ]
    )

    # Audit trail

    create_audit_log_service(
        actor=legal_user,
        action=AuditLog.ACTION_APPROVE,
        target_model="VendorCredentialDispatch",
        target_object_id=str(dispatch.id),
        previous_state={
            "legal_verification_status": previous_dispatch_status,
            "vendor_status": previous_vendor_status,
            "user_active": False,
            "is_event_eligible": False,
        },
        new_state={
            "legal_verification_status": VendorCredentialDispatch.LEGAL_STATUS_APPROVED,
            "vendor_status": vendor.status,
            "user_active": True,
            "is_event_eligible": True,
            "event_eligibility_status": Vendor.ELIGIBILITY_ELIGIBLE,
            "notes": dispatch.legal_notes,
        },
    )

    # 1. Notify Vendor: profile approved and eligible for events

    notify_vendor_users(
        vendor=vendor,
        notification_type=Notification.TYPE_KYC_REQUEST,
        title="Profile Legally Approved & Eligible for Events",
        message=(
            "Your vendor profile and KYC compliance documents have been reviewed and approved by the Legal Manager. "
            "Your account is activated and you are eligible to participate in applicable procurement events, "
            "subject to continuing compliance and document validity."
        ),
        target_url="/vendor/overview/",
    )

    # Email notification to vendor

    vendor_email = (user and user.email) or vendor.email

    if vendor_email:

        try:

            send_mail(
                subject="ProcureSphere 360 - Profile Legally Approved & Event Eligible",
                message=(
                    f"Dear {vendor.legal_name},\n\n"
                    "Your vendor profile and compliance documents have been reviewed and approved by Legal Manager.\n"
                    "Your portal account is active, and you are eligible to participate in applicable procurement events.\n\n"
                    "ProcureSphere 360 Procurement Team"
                ),
                from_email=None,
                recipient_list=[vendor_email],
                fail_silently=True,
            )

        except Exception:

            pass

    # 2. Notify Procurement Executive who registered vendor

    pe_user = vendor.created_by or dispatch.created_by

    if pe_user and pe_user.is_active:

        notify_users(
            users=[pe_user],
            notification_type=Notification.TYPE_KYC_REQUEST,
            title=f"Vendor Approved: {vendor.legal_name} is Event-Eligible",
            message=(
                f"Vendor '{vendor.legal_name}' ({vendor.vendor_number}) has been legally verified and approved by {legal_user.get_full_name() or legal_user.email}. "
                "The vendor is now ACTIVE and eligible to participate in sourcing events."
            ),
            target_url=f"/vendors/{vendor.id}/",
        )

        if pe_user.email:

            try:

                send_mail(
                    subject=f"ProcureSphere 360 - Vendor Approved: {vendor.legal_name}",
                    message=(
                        f"Dear {pe_user.get_full_name() or 'Procurement Executive'},\n\n"
                        f"Vendor '{vendor.legal_name}' ({vendor.vendor_number}) has been verified and approved by Legal Manager.\n"
                        "The vendor is now ACTIVE and eligible to participate in sourcing events.\n\n"
                        "ProcureSphere 360 System"
                    ),
                    from_email=None,
                    recipient_list=[pe_user.email],
                    fail_silently=True,
                )

            except Exception:

                pass

    return dispatch


@transaction.atomic
def legal_reject_vendor_credentials_service(
    *,
    dispatch_id: str | uuid.UUID,
    legal_user: User,
    notes: str,
    rejection_type: str = "CHANGES_REQUIRED",
) -> VendorCredentialDispatch:
    """

    Rejects the vendor credentials dispatch as Legal Manager.

    Keeps user account deactivated (is_active=False), revokes event eligibility,

    and transitions vendor to CHANGES_REQUIRED.

    Requires reviewer notes. Dispatches notifications to Vendor and Procurement Executive.

    Records an immutable AuditLog entry.

    """

    if not can_legal_verify_vendor(legal_user):

        raise PermissionDenied(
            "Permission Denied: Only Legal Managers and Super Admins can verify vendor credentials."
        )

    if not (notes or "").strip():

        raise ValidationError("Reviewer notes are mandatory when rejecting vendor credentials.")

    dispatch = (
        VendorCredentialDispatch.objects.select_for_update()
        .select_related("vendor", "user")
        .filter(pk=dispatch_id)
        .first()
    )

    if not dispatch:
        dispatch = (
            VendorCredentialDispatch.objects.select_for_update()
            .select_related("vendor", "user")
            .filter(vendor_id=dispatch_id)
            .order_by("-created_at")
            .first()
        )
    if not dispatch:
        target_vendor = Vendor.objects.select_for_update().filter(pk=dispatch_id).first()
        if not target_vendor:
            raise ValidationError("Vendor credential dispatch or vendor record not found.")
        target_user = User.objects.filter(vendor=target_vendor).first()
        dispatch = VendorCredentialDispatch.objects.create(
            vendor=target_vendor,
            user=target_user,
            sent_to=target_vendor.email or "",
            created_by=legal_user,
            legal_verification_status=VendorCredentialDispatch.LEGAL_STATUS_PENDING,
        )
    vendor = dispatch.vendor

    user = dispatch.user

    previous_dispatch_status = dispatch.legal_verification_status

    dispatch.legal_verification_status = VendorCredentialDispatch.LEGAL_STATUS_REJECTED

    dispatch.legal_verified_by = legal_user

    dispatch.legal_verified_at = timezone.now()

    dispatch.legal_notes = notes.strip()

    dispatch.save(
        update_fields=[
            "legal_verification_status",
            "legal_verified_by",
            "legal_verified_at",
            "legal_notes",
            "updated_at",
        ]
    )

    # Vendor user account remains active so vendor can log in to view feedback and submit corrections.

    previous_vendor_status = vendor.status

    is_outright_reject = rejection_type.strip().upper() == "REJECT"

    vendor.status = Vendor.STATUS_REJECTED if is_outright_reject else Vendor.STATUS_CHANGES_REQUIRED

    vendor.is_event_eligible = False

    vendor.event_eligibility_status = Vendor.ELIGIBILITY_INELIGIBLE

    vendor.status_notes = notes.strip()

    vendor.save(
        update_fields=[
            "status",
            "status_notes",
            "is_event_eligible",
            "event_eligibility_status",
            "updated_at",
        ]
    )

    # Audit trail

    create_audit_log_service(
        actor=legal_user,
        action=AuditLog.ACTION_REJECT,
        target_model="VendorCredentialDispatch",
        target_object_id=str(dispatch.id),
        previous_state={
            "legal_verification_status": previous_dispatch_status,
            "vendor_status": previous_vendor_status,
            "is_event_eligible": False,
        },
        new_state={
            "legal_verification_status": VendorCredentialDispatch.LEGAL_STATUS_REJECTED,
            "vendor_status": vendor.status,
            "is_event_eligible": False,
            "event_eligibility_status": Vendor.ELIGIBILITY_INELIGIBLE,
            "notes": notes.strip(),
        },
    )

    # 1. Notify Vendor: changes required with specific feedback

    if user:

        Notification.objects.create(
            recipient=user,
            notification_type=Notification.TYPE_KYC_REQUEST,
            title="Vendor Profile Review: Action Required",
            message=(
                f"Your vendor portal registration was reviewed by Legal Manager. Status: Changes Required. "
                f"Reviewer notes: {notes.strip()}. Please address the requested changes to proceed with event eligibility."
            ),
            target_url="/vendor/documents/",
        )

    other_users = [
        u for u in User.objects.filter(vendor=vendor, is_active=True) if not user or u.id != user.id
    ]

    if other_users:

        notify_users(
            users=other_users,
            notification_type=Notification.TYPE_KYC_REQUEST,
            title="Vendor Profile Review: Action Required",
            message=(
                f"Your vendor portal registration was reviewed by Legal Manager. Status: Changes Required. "
                f"Reviewer notes: {notes.strip()}. Please address the requested changes to proceed with event eligibility."
            ),
            target_url="/vendor/documents/",
        )

    # 2. Notify Procurement Executive

    pe_user = vendor.created_by or dispatch.created_by

    if pe_user and pe_user.is_active:

        notify_users(
            users=[pe_user],
            notification_type=Notification.TYPE_KYC_REQUEST,
            title=f"Vendor Verification Rejected: {vendor.legal_name}",
            message=(
                f"Vendor '{vendor.legal_name}' was rejected by Legal Manager {legal_user.get_full_name() or legal_user.email}. "
                f"Feedback: {notes.strip()}."
            ),
            target_url=f"/vendors/{vendor.id}/",
        )

    return dispatch


def scan_vendor_document_expirations_service(now=None) -> dict:
    """

    Idempotent scanner for vendor KYC document expirations and renewal reminders.

    - Documents with expiry_date < today: marked EXPIRED, is_verified=False.

      If mandatory, vendor event eligibility is suspended (is_event_eligible=False).

      Notifications dispatched to Vendor, Procurement Executive, and Legal Manager.

    - Documents expiring in 30, 15, or 7 days: renewal reminders dispatched.

    """

    today = (now or timezone.now()).date()

    expired_count = 0

    reminders_sent = 0

    newly_suspended_count = 0

    # 1. Process passed expirations

    expired_docs = (
        VendorDocument.objects.filter(expiry_date__lt=today)
        .exclude(status=VendorDocument.STATUS_EXPIRED)
        .select_related("vendor", "vendor__created_by")
    )

    for doc in expired_docs:

        with transaction.atomic():

            previous_status = doc.status

            previous_is_verified = bool(doc.is_verified)

            doc.status = VendorDocument.STATUS_EXPIRED

            doc.is_verified = False

            doc.save(update_fields=["status", "is_verified", "updated_at"])

            VendorDocumentReviewHistory.objects.create(
                document=doc,
                reviewer=None,
                action="EXPIRED",
                notes=f"Document expired on {doc.expiry_date.isoformat()}.",
                previous_status=previous_status,
                new_status=VendorDocument.STATUS_EXPIRED,
            )

            create_audit_log_service(
                actor=None,
                action=AuditLog.ACTION_UPDATE,
                target_model="VendorDocument",
                target_object_id=str(doc.id),
                previous_state={"status": previous_status, "is_verified": previous_is_verified},
                new_state={
                    "status": VendorDocument.STATUS_EXPIRED,
                    "is_verified": False,
                    "reason": "Passed validity expiry date",
                },
            )

            vendor = doc.vendor

            mandatory_codes = ProvisionalKYCPolicy.get_mandatory_doc_types(vendor)

            if doc.document_type in mandatory_codes and vendor.is_event_eligible:

                vendor.is_event_eligible = False

                vendor.event_eligibility_status = Vendor.ELIGIBILITY_EXPIRED

                vendor.save(
                    update_fields=["is_event_eligible", "event_eligibility_status", "updated_at"]
                )

                newly_suspended_count += 1

                create_audit_log_service(
                    actor=None,
                    action=AuditLog.ACTION_UPDATE,
                    target_model="Vendor",
                    target_object_id=str(vendor.id),
                    previous_state={
                        "is_event_eligible": True,
                        "event_eligibility_status": Vendor.ELIGIBILITY_ELIGIBLE,
                    },
                    new_state={
                        "is_event_eligible": False,
                        "event_eligibility_status": Vendor.ELIGIBILITY_EXPIRED,
                        "reason": f"Mandatory document '{doc.title}' expired",
                    },
                )

                # Notifications

                notify_vendor_users(
                    vendor=vendor,
                    notification_type=Notification.TYPE_KYC_REQUEST,
                    title=f"KYC Document Expired: {doc.title}",
                    message=(
                        f"Mandatory document '{doc.title}' ({doc.get_document_type_display()}) expired on {doc.expiry_date}. "
                        "Your event participation eligibility has been temporarily suspended. Please upload a renewed document."
                    ),
                    target_url="/vendor/documents/",
                )

                if vendor.created_by and vendor.created_by.is_active:

                    notify_users(
                        users=[vendor.created_by],
                        notification_type=Notification.TYPE_KYC_REQUEST,
                        title=f"Compliance Alert: Document Expired for {vendor.legal_name}",
                        message=f"Mandatory KYC document '{doc.title}' for vendor '{vendor.legal_name}' has expired. Event eligibility suspended.",
                        target_url=f"/vendors/{vendor.id}/",
                    )

                legal_users = User.objects.filter(role__code=Role.LEGAL_MGR, is_active=True)

                if legal_users.exists():

                    notify_users(
                        users=legal_users,
                        notification_type=Notification.TYPE_KYC_REQUEST,
                        title=f"KYC Expiry: {vendor.legal_name}",
                        message=f"Vendor '{vendor.legal_name}' mandatory document '{doc.title}' expired. Eligibility revoked.",
                        target_url=f"/vendors/{vendor.id}/",
                    )

            expired_count += 1

    # 2. Upcoming expiry reminders (30, 15, 7 days)

    for reminder_days in ProvisionalKYCPolicy.EXPIRY_REMINDER_DAYS:

        target_date = today + timezone.timedelta(days=reminder_days)

        upcoming_docs = VendorDocument.objects.filter(
            expiry_date=target_date,
            status=VendorDocument.STATUS_VERIFIED,
        ).select_related("vendor", "vendor__created_by")

        for doc in upcoming_docs:

            vendor = doc.vendor

            already_notified = Notification.objects.filter(
                recipient__in=User.objects.filter(vendor=vendor),
                notification_type=Notification.TYPE_KYC_REQUEST,
                title=f"Renewal Warning ({reminder_days} Days): {doc.title}",
                created_at__date=today,
            ).exists()

            if not already_notified:

                notify_vendor_users(
                    vendor=vendor,
                    notification_type=Notification.TYPE_KYC_REQUEST,
                    title=f"Renewal Warning ({reminder_days} Days): {doc.title}",
                    message=f"Document '{doc.title}' expires in {reminder_days} days ({doc.expiry_date}). Please prepare and submit renewal documentation.",
                    target_url="/vendor/documents/",
                )

                reminders_sent += 1

    total_suspended_vendors = (
        Vendor.objects.filter(
            event_eligibility_status__in=[Vendor.ELIGIBILITY_EXPIRED, Vendor.ELIGIBILITY_SUSPENDED],
            documents__status=VendorDocument.STATUS_EXPIRED,
        )
        .distinct()
        .count()
    )

    return {
        "expired_documents": expired_count,
        "expired_count": expired_count,
        "reminders_sent": reminders_sent,
        "suspended_vendors": newly_suspended_count,
        "total_suspended_vendors": total_suspended_vendors,
    }


@transaction.atomic
def request_vendor_changes_service(*, vendor: Vendor, reviewer: User, notes: str) -> Vendor:
    """

    Transitions Vendor to CHANGES_REQUIRED and notifies vendor with reviewer notes.

    """

    return set_vendor_status_governance_service(
        vendor=vendor,
        actor=reviewer,
        new_status=Vendor.STATUS_CHANGES_REQUIRED,
        notes=notes,
    )


@transaction.atomic
def create_vendor_contact_service(
    *,
    vendor: Vendor,
    user: User,
    data: dict,
) -> VendorContact:
    """

    Creates a new authorized vendor contact for the vendor.

    If is_primary is set, demotes other contacts of this vendor.

    """

    if vendor.status == Vendor.STATUS_SUSPENDED:

        raise ValidationError(
            f"Vendor '{vendor.legal_name}' is suspended. Contact creation is frozen."
        )

    first_name = (data.get("first_name") or "").strip()

    last_name = (data.get("last_name") or "").strip()

    email = (data.get("email") or "").strip()

    phone = (data.get("phone") or "").strip()

    designation = (data.get("designation") or "").strip()

    is_primary = bool(data.get("is_primary", False))

    if not first_name or not last_name or not email:

        raise ValidationError("First name, last name, and email are required.")

    from django.core.validators import validate_email as dj_validate_email

    try:
        dj_validate_email(email)
    except ValidationError:
        raise ValidationError(f"Invalid email address '{email}'.")

    if is_primary:

        vendor.contacts.filter(is_primary=True).update(is_primary=False)

    contact = VendorContact.objects.create(
        vendor=vendor,
        first_name=first_name,
        last_name=last_name,
        email=email,
        phone=phone,
        designation=designation,
        is_primary=is_primary,
    )

    create_audit_log_service(
        actor=user,
        action=AuditLog.ACTION_CREATE,
        target_model="VendorContact",
        target_object_id=str(contact.id),
        new_state={
            "vendor": vendor.legal_name,
            "name": f"{contact.first_name} {contact.last_name}",
            "email": contact.email,
            "designation": contact.designation,
            "is_primary": contact.is_primary,
        },
    )

    return contact


@transaction.atomic
def update_vendor_contact_service(
    *,
    contact: VendorContact,
    vendor: Vendor,
    user: User,
    data: dict,
) -> VendorContact:
    """

    Updates an authorized vendor contact.

    Enforces strict vendor-level isolation (contact must belong to vendor).

    """

    if vendor.status == Vendor.STATUS_SUSPENDED:

        raise ValidationError(
            f"Vendor '{vendor.legal_name}' is suspended. Contact updates are frozen."
        )

    if contact.vendor_id != vendor.id:

        raise PermissionDenied(
            "You do not have permission to modify a contact belonging to another vendor."
        )

    previous_state = {
        "first_name": contact.first_name,
        "last_name": contact.last_name,
        "email": contact.email,
        "phone": contact.phone,
        "designation": contact.designation,
        "is_primary": contact.is_primary,
    }

    if "first_name" in data:
        fn = (data["first_name"] or "").strip()
        if not fn:
            raise ValidationError("First name cannot be blank.")
        contact.first_name = fn

    if "last_name" in data:
        ln = (data["last_name"] or "").strip()
        if not ln:
            raise ValidationError("Last name cannot be blank.")
        contact.last_name = ln

    if "email" in data:
        em = (data["email"] or "").strip()
        if not em:
            raise ValidationError("Email cannot be blank.")
        from django.core.validators import validate_email as dj_validate_email

        try:
            dj_validate_email(em)
        except ValidationError:
            raise ValidationError(f"Invalid email address '{em}'.")
        contact.email = em

    if "phone" in data:

        contact.phone = (data["phone"] or "").strip()

    if "designation" in data:

        contact.designation = (data["designation"] or "").strip()

    if "is_primary" in data:

        is_primary = bool(data["is_primary"])

        if is_primary:

            vendor.contacts.exclude(pk=contact.pk).filter(is_primary=True).update(is_primary=False)

        contact.is_primary = is_primary

    contact.save()

    create_audit_log_service(
        actor=user,
        action=AuditLog.ACTION_UPDATE,
        target_model="VendorContact",
        target_object_id=str(contact.id),
        previous_state=previous_state,
        new_state={
            "vendor": vendor.legal_name,
            "name": f"{contact.first_name} {contact.last_name}",
            "email": contact.email,
            "designation": contact.designation,
            "is_primary": contact.is_primary,
        },
    )

    return contact


@transaction.atomic
def delete_vendor_contact_service(
    *,
    contact: VendorContact,
    vendor: Vendor,
    user: User,
) -> None:
    """

    Deletes an authorized vendor contact.

    Enforces strict vendor-level isolation.

    """

    if vendor.status == Vendor.STATUS_SUSPENDED:

        raise ValidationError(
            f"Vendor '{vendor.legal_name}' is suspended. Contact deletion is frozen."
        )

    if contact.vendor_id != vendor.id:

        raise PermissionDenied(
            "You do not have permission to delete a contact belonging to another vendor."
        )

    contact_info = {
        "vendor": vendor.legal_name,
        "name": f"{contact.first_name} {contact.last_name}",
        "email": contact.email,
    }

    contact_id = str(contact.id)

    contact.delete()

    create_audit_log_service(
        actor=user,
        action=AuditLog.ACTION_DELETE,
        target_model="VendorContact",
        target_object_id=contact_id,
        previous_state=contact_info,
        new_state=None,
    )


# ── Bulk Vendor Import & Organization Onboarding Services ───────────────────


@transaction.atomic
def clone_single_vendor_for_org(source_vendor: Vendor, target_org, actor=None) -> Optional[Vendor]:
    """

    Safely clones an existing active master vendor into target_org with a unique

    vendor number and organization-scoped tax identifier so tenant isolation is preserved.

    """

    from apps.core.services import generate_document_number

    # Unique TIN for tenant

    base_tin = (source_vendor.tax_identification_number or "").strip()

    target_tin = (
        f"{base_tin}-{target_org.code}"
        if base_tin
        else f"TIN-{target_org.code}-{uuid.uuid4().hex[:6].upper()}"
    )

    # Avoid duplicate creation if already imported

    existing = Vendor.objects.filter(
        organization=target_org, legal_name__iexact=source_vendor.legal_name
    ).first()

    if existing:

        return existing

    new_v_num = generate_document_number(Vendor, "vendor_number", "VND")

    pan_val = source_vendor.pan_number or ""

    gstin_val = source_vendor.gstin or ""

    cloned_vendor = Vendor.objects.create(
        legal_name=source_vendor.legal_name,
        trade_name=source_vendor.trade_name or source_vendor.legal_name,
        vendor_number=new_v_num,
        tax_identification_number=target_tin,
        pan_number=pan_val,
        gstin=gstin_val,
        registration_number=source_vendor.registration_number or "",
        category=source_vendor.category,
        organization=target_org,
        status=Vendor.STATUS_ACTIVE,
        created_by=actor,
        status_notes=f"Imported from master catalog ({source_vendor.vendor_number}) for {target_org.name}.",
    )

    # Clone primary contact

    primary_c = (
        source_vendor.contacts.filter(is_primary=True).first() or source_vendor.contacts.first()
    )

    if primary_c:

        VendorContact.objects.create(
            vendor=cloned_vendor,
            first_name=primary_c.first_name,
            last_name=primary_c.last_name,
            email=primary_c.email,
            phone=primary_c.phone,
            designation=primary_c.designation,
            is_primary=True,
        )

    create_audit_log_service(
        actor=actor,
        action=AuditLog.ACTION_CREATE,
        target_model="Vendor",
        target_object_id=str(cloned_vendor.id),
        previous_state=None,
        new_state={
            "vendor_number": cloned_vendor.vendor_number,
            "legal_name": cloned_vendor.legal_name,
            "organization": target_org.code,
            "source_master": source_vendor.vendor_number,
            "status": cloned_vendor.status,
        },
    )

    return cloned_vendor


@transaction.atomic
def import_standard_vendors_for_org_service(target_org, actor=None) -> int:
    """

    Imports all distinct active approved vendors into target_org so that newly created

    organizations have immediate access to standard supplier master records.

    """

    # Distinct active vendors by legal name

    active_vendors = (
        Vendor.objects.filter(status=Vendor.STATUS_ACTIVE)
        .exclude(organization=target_org)
        .select_related("category")
        .order_by("legal_name")
    )

    seen_names = set()

    imported_count = 0

    for v in active_vendors:

        norm_name = v.legal_name.strip().lower()

        if norm_name in seen_names:

            continue

        seen_names.add(norm_name)

        clone = clone_single_vendor_for_org(v, target_org, actor)

        if clone:

            imported_count += 1

    return imported_count


@transaction.atomic
def bulk_import_vendors_from_csv_service(
    *, csv_file, target_org, actor=None
) -> Tuple[int, List[str]]:
    """

    Parses a CSV file and imports vendor master records into the target organization.

    Expected CSV columns:

    Legal Name, Tax ID, Category Code, Contact Email, Address, Phone, Trade Name, PAN, GSTIN

    """

    import csv
    import io

    from apps.core.services import generate_document_number

    errors = []

    created_count = 0

    try:

        decoded_file = csv_file.read().decode("utf-8-sig")

    except UnicodeDecodeError:

        try:

            csv_file.seek(0)

            decoded_file = csv_file.read().decode("latin-1")

        except Exception as e:

            return 0, [f"Unable to read file encoding: {str(e)}"]

    reader = csv.DictReader(io.StringIO(decoded_file))

    if not reader.fieldnames:

        return 0, ["CSV file is empty or does not contain column headers."]

    # Normalize header mapping

    header_map = {}

    for h in reader.fieldnames:

        cleaned_h = h.strip().lower().replace(" ", "_").replace("-", "_")

        header_map[cleaned_h] = h

    for row_idx, row in enumerate(reader, start=2):

        def get_val(*keys, default=""):

            for k in keys:

                if k in header_map and row.get(header_map[k]):

                    val = row[header_map[k]].strip()

                    if val:

                        return val

            return default

        legal_name = get_val("legal_name", "vendor_name", "name")

        tax_id = get_val("tax_id", "tax_identification_number", "tin", "tax_identifier")

        cat_code = get_val("category_code", "category", "cat")

        contact_email = get_val("contact_email", "email", "admin_email")

        phone = get_val("phone", "phone_number", "telephone")

        trade_name = get_val("trade_name", default=legal_name)

        pan = get_val("pan", "pan_number")

        gstin = get_val("gstin", "gst")

        norm_pan = normalize_tax_identifier(pan) if pan else ""
        norm_gstin = normalize_tax_identifier(gstin) if gstin else ""
        try:
            if norm_pan:
                validate_pan_number(norm_pan)
            if norm_gstin:
                validate_gstin(norm_gstin)
            if norm_pan and norm_gstin:
                validate_pan_gstin_consistency(norm_pan, norm_gstin)
        except ValidationError as exc:
            errors.append(f"Row {row_idx}: {exc.messages[0]}")
            continue

        if not legal_name:

            errors.append(f"Row {row_idx}: 'Legal Name' is required.")

            continue

        try:

            legal_name = validate_no_html_or_script(legal_name, "Legal Name")

            trade_name = validate_no_html_or_script(trade_name, "Trade Name")

        except ValidationError as exc:

            errors.append(f"Row {row_idx}: {exc.messages[0]}")

            continue

        if not tax_id:

            # Generate tenant-scoped tax ID

            tax_id = f"TIN-{target_org.code}-{uuid.uuid4().hex[:8].upper()}"

        if Vendor.objects.filter(tax_identification_number=tax_id).exists():

            # If tax ID exists globally, append tenant suffix

            tax_id = f"{tax_id}-{target_org.code}"

            if Vendor.objects.filter(tax_identification_number=tax_id).exists():

                tax_id = f"{tax_id}-{uuid.uuid4().hex[:4].upper()}"

        # Category resolution

        category = None

        if cat_code:

            category = VendorCategory.objects.filter(code__iexact=cat_code).first()

            if not category:

                category = VendorCategory.objects.filter(name__icontains=cat_code).first()

        if not category:

            category = VendorCategory.objects.filter(code="GEN-SUPPLY").first()

            if not category:

                category, _ = VendorCategory.objects.get_or_create(
                    code="GEN-SUPPLY",
                    defaults={
                        "name": "General Supplies & Services",
                        "description": "Standard procurement category",
                    },
                )

        v_num = generate_document_number(Vendor, "vendor_number", "VND")

        vendor = Vendor.objects.create(
            legal_name=legal_name,
            trade_name=trade_name,
            vendor_number=v_num,
            tax_identification_number=tax_id,
            pan_number=norm_pan,
            gstin=norm_gstin,
            category=category,
            organization=target_org,
            status=Vendor.STATUS_SUBMITTED,
            created_by=actor,
            status_notes=f"Imported via CSV file on {timezone.now().strftime('%Y-%m-%d')} for {target_org.name}; awaiting KYC verification.",
        )

        if contact_email:

            name_parts = legal_name.split()

            first_name = name_parts[0] if name_parts else "Vendor"

            last_name = " ".join(name_parts[1:]) if len(name_parts) > 1 else "Representative"

            VendorContact.objects.create(
                vendor=vendor,
                first_name=first_name,
                last_name=last_name,
                email=contact_email,
                phone=phone,
                designation="Primary Contact",
                is_primary=True,
            )

        create_audit_log_service(
            actor=actor,
            action=AuditLog.ACTION_CREATE,
            target_model="Vendor",
            target_object_id=str(vendor.id),
            previous_state=None,
            new_state={
                "vendor_number": vendor.vendor_number,
                "legal_name": vendor.legal_name,
                "organization": target_org.code,
                "import_method": "CSV",
            },
        )

        created_count += 1

    return created_count, errors
