import logging
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from apps.accounts.models import Role
from apps.core.validators import (
    parse_uuid_or_404,
    validate_invoice_number,
    validate_payment_reference,
)
from apps.invoices.models import MatchException, MatchTolerancePolicy, SupplierInvoice
from apps.invoices.services import (
    approve_supplier_invoice_service,
    create_supplier_invoice_service,
    mark_invoice_paid_service,
    reject_supplier_invoice_service,
    request_invoice_correction_service,
    resolve_match_exception_service,
    run_3_way_match_service,
)
from apps.orders.models import PurchaseOrder
from apps.receipts.models import GoodsReceipt
from apps.vendors.models import Vendor

from .selectors import scope_invoices_queryset

logger = logging.getLogger(__name__)

INTERNAL_INVOICE_ROLES = [
    Role.FINANCE_AP,
    Role.SUPER_ADMIN,
    Role.AUDITOR,
    Role.PROC_MGR,
    Role.PROC_EXEC,
    Role.STORES_RECEIVER,
    "FINANCE_AP",
    "SUPER_ADMIN",
    "AUDITOR",
    "PROC_MGR",
    "PROC_EXEC",
    "STORES_RECEIVER",
]


def _enforce_internal_invoice_access(request, allowed_roles=None):
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )
    if not user.is_authenticated:
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied("Authentication required.")
    if user.is_superuser:
        return
    if getattr(user, "is_vendor", False) or role_code in [Role.VENDOR_USER, "VENDOR_USER"]:
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied(
            "External vendors are not authorized to access internal invoice workflows."
        )
    target_roles = allowed_roles if allowed_roles is not None else INTERNAL_INVOICE_ROLES
    if role_code not in target_roles:
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied(
            "Permission denied: insufficient role privileges for this invoice operation."
        )


def _get_user_role(user):
    if not user or not user.is_authenticated:
        return None
    return getattr(user, "role_code", None) or (
        user.role.code if getattr(user, "role", None) else None
    )


@login_required(login_url="/login/")
def list_view(request):
    _enforce_internal_invoice_access(
        request,
        allowed_roles=[
            Role.FINANCE_AP,
            Role.SUPER_ADMIN,
            Role.AUDITOR,
            Role.PROC_MGR,
            Role.PROC_EXEC,
            Role.STORES_RECEIVER,
            "FINANCE_AP",
            "SUPER_ADMIN",
            "AUDITOR",
            "PROC_MGR",
            "PROC_EXEC",
            "STORES_RECEIVER",
        ],
    )
    items = scope_invoices_queryset(
        SupplierInvoice.objects.select_related("vendor", "po"), request.user
    ).order_by("-created_at")
    user_role = _get_user_role(request.user) or ""
    is_finance = request.user.is_superuser or user_role in [Role.FINANCE_AP, "FINANCE_AP"]
    is_proc = user_role in [Role.PROC_EXEC, Role.PROC_MGR, "PROC_EXEC", "PROC_MGR"]
    return render(
        request,
        "pages/invoices/list.html",
        {
            "items": items,
            "is_finance": is_finance,
            "is_proc": is_proc,
        },
    )


@login_required(login_url="/login/")
def tolerance_settings_view(request):
    _enforce_internal_invoice_access(
        request, allowed_roles=[Role.FINANCE_AP, Role.SUPER_ADMIN, "FINANCE_AP", "SUPER_ADMIN"]
    )
    policy = MatchTolerancePolicy.get_current()
    role_code = getattr(request.user, "role_code", "") or (
        request.user.role.code if hasattr(request.user, "role") and request.user.role else ""
    )
    role_str = str(role_code or "").upper()
    is_admin = (
        getattr(request.user, "is_superuser", False)
        or role_str in ("SUPER_ADMIN", "ADMIN")
        or request.path.startswith("/superadmin/")
    )
    base_layout = "layouts/superadmin_base.html" if is_admin else "layouts/finance_base.html"
    if request.method == "POST":
        price_raw = request.POST.get("price_tolerance_pct", "").strip()
        qty_raw = request.POST.get("qty_tolerance_pct", "").strip()

        price_error = None
        qty_error = None

        if not price_raw:
            price_error = "Price Variance Tolerance (%) is required."
        elif not price_raw.isdigit():
            price_error = "Price Variance Tolerance (%) must be a whole number between 0 and 100 without decimals."
        elif not (0 <= int(price_raw) <= 100):
            price_error = "Price Variance Tolerance (%) must be between 0 and 100."

        if not qty_raw:
            qty_error = "Quantity Variance Tolerance (%) is required."
        elif not qty_raw.isdigit():
            qty_error = "Quantity Variance Tolerance (%) must be a whole number between 0 and 100 without decimals."
        elif not (0 <= int(qty_raw) <= 100):
            qty_error = "Quantity Variance Tolerance (%) must be between 0 and 100."

        if price_error or qty_error:
            return render(
                request,
                "pages/invoices/settings.html",
                {
                    "policy": policy,
                    "price_error": price_error,
                    "qty_error": qty_error,
                    "submitted_price": price_raw,
                    "submitted_qty": qty_raw,
                    "base_layout": base_layout,
                },
            )

        try:
            price_int = int(price_raw)
            qty_int = int(qty_raw)

            policy.price_tolerance_pct = Decimal(price_int) / Decimal("100")
            policy.qty_tolerance_pct = Decimal(qty_int) / Decimal("100")
            policy.save()
            messages.success(request, "Tolerance settings updated successfully.")
            if request.path.startswith("/superadmin/"):
                return redirect("superadmin:rules")
            return redirect("tolerance_settings")
        except Exception:
            messages.error(request, "Invalid input for tolerances.")

    return render(
        request, "pages/invoices/settings.html", {"policy": policy, "base_layout": base_layout}
    )


@login_required(login_url="/login/")
def invoice_detail_view(request, invoice_id):
    _enforce_internal_invoice_access(request)
    invoice_uuid = parse_uuid_or_404(invoice_id, label="Invoice")
    invoice = get_object_or_404(
        scope_invoices_queryset(
            SupplierInvoice.objects.select_related("vendor", "po").prefetch_related(
                "lines__po_line",
                "exceptions",
                "po__receipts__received_by",
                "po__receipts__lines__inspection",
                "po__receipts__lines__po_line",
            ),
            request.user,
        ),
        id=invoice_uuid,
    )
    user_role = getattr(request.user, "role_code", None) or (
        request.user.role.code if hasattr(request.user, "role") and request.user.role else ""
    )
    is_finance = request.user.is_superuser or user_role in [Role.FINANCE_AP, "FINANCE_AP"]
    is_proc = user_role in [Role.PROC_EXEC, Role.PROC_MGR, "PROC_EXEC", "PROC_MGR"]

    has_open_exceptions = invoice.exceptions.filter(status=MatchException.STATUS_OPEN).exists()
    layout_map = {
        Role.PROC_MGR: "manager/base_manager.html",
        Role.SUPER_ADMIN: "layouts/superadmin_base.html",
        Role.AUDITOR: "audit/base_auditor.html",
        Role.PROC_EXEC: "base.html",
        Role.FINANCE_AP: "layouts/finance_base.html",
        "PROC_MGR": "manager/base_manager.html",
        "SUPER_ADMIN": "layouts/superadmin_base.html",
        "AUDITOR": "audit/base_auditor.html",
        "PROC_EXEC": "base.html",
        "FINANCE_AP": "layouts/finance_base.html",
    }
    base_layout = layout_map.get(user_role, "layouts/finance_base.html")
    return render(
        request,
        "pages/invoices/detail.html",
        {
            "invoice": invoice,
            "base_layout": base_layout,
            "user_role": user_role,
            "is_finance": is_finance,
            "is_proc": is_proc,
            "can_validate": is_finance
            and invoice.status
            in [
                SupplierInvoice.STATUS_RECEIVED,
                SupplierInvoice.STATUS_VALIDATION,
                SupplierInvoice.STATUS_EXCEPTION,
            ],
            "can_approve": is_finance
            and invoice.status
            in [
                SupplierInvoice.STATUS_APPROVAL,
                SupplierInvoice.STATUS_RECEIVED,
            ]
            and not has_open_exceptions,
            "can_reject": is_finance
            and invoice.status
            not in [
                SupplierInvoice.STATUS_PAID,
                SupplierInvoice.STATUS_REJECTED,
            ],
            "can_request_correction": is_finance
            and invoice.status
            not in [
                SupplierInvoice.STATUS_PAID,
                SupplierInvoice.STATUS_REJECTED,
            ],
            "can_pay": is_finance and invoice.status == SupplierInvoice.STATUS_READY_FOR_PAYMENT,
        },
    )


@login_required(login_url="/login/")
def validate_invoice_view(request, invoice_id):
    """
    Finance validation action:
    Executes automated 3-way match validation against PO and Goods Receipts.
    Strictly restricted to Finance & AP and Super Admin.
    Procurement Executive and Procurement Manager have read-only visibility.
    """
    _enforce_internal_invoice_access(
        request, allowed_roles=[Role.FINANCE_AP, Role.SUPER_ADMIN, "FINANCE_AP", "SUPER_ADMIN"]
    )
    invoice_uuid = parse_uuid_or_404(invoice_id, label="Invoice")
    invoice = get_object_or_404(
        scope_invoices_queryset(SupplierInvoice.objects.all(), request.user), id=invoice_uuid
    )
    if request.method == "POST":
        try:
            run_3_way_match_service(invoice=invoice, user=request.user)
            messages.success(request, f"Invoice {invoice.invoice_number} validated successfully.")
        except Exception as e:
            messages.error(request, f"Validation failed: {str(e)}")
    return redirect("invoice_detail", invoice_id=invoice.id)


@login_required(login_url="/login/")
def exceptions_list_view(request):
    _enforce_internal_invoice_access(request)
    scoped_invoices = scope_invoices_queryset(SupplierInvoice.objects.all(), request.user)
    exceptions = MatchException.objects.filter(
        invoice__in=scoped_invoices, status=MatchException.STATUS_OPEN
    ).order_by("-created_at")
    return render(request, "pages/invoices/exceptions_list.html", {"exceptions": exceptions})


@login_required(login_url="/login/")
def exception_detail_view(request, exception_id):
    _enforce_internal_invoice_access(request)
    exception_uuid = parse_uuid_or_404(exception_id, label="Match exception")
    scoped_invoices = scope_invoices_queryset(SupplierInvoice.objects.all(), request.user)
    exception = get_object_or_404(
        MatchException.objects.filter(invoice__in=scoped_invoices), id=exception_uuid
    )
    return render(request, "pages/invoices/exception_detail.html", {"exception": exception})


@login_required(login_url="/login/")
def resolve_exception_view(request, exception_id):
    _enforce_internal_invoice_access(
        request, allowed_roles=[Role.FINANCE_AP, Role.SUPER_ADMIN, "FINANCE_AP", "SUPER_ADMIN"]
    )
    exception_uuid = parse_uuid_or_404(exception_id, label="Match exception")

    if request.method == "POST":
        scoped_invoices = scope_invoices_queryset(SupplierInvoice.objects.all(), request.user)
        exception = get_object_or_404(
            MatchException.objects.filter(invoice__in=scoped_invoices), id=exception_uuid
        )
        action = request.POST.get("action")  # 'RESOLVE' or 'REJECT'
        notes = request.POST.get("resolution_notes", "").strip()

        if not notes:
            messages.error(request, "Resolution notes are required and cannot be empty.")
            return redirect("exception_detail", exception_id=exception_id)

        try:
            resolve_match_exception_service(
                match_exception=exception,
                resolved_by_user=request.user,
                resolution_notes=notes,
                action=action,
            )
            messages.success(request, f"Exception successfully {action.lower()}d.")
            return redirect("exceptions_list")
        except Exception as e:
            messages.error(request, f"Error: {str(e)}")
            return redirect("exception_detail", exception_id=exception_id)

    return redirect("exceptions_list")


@login_required(login_url="/login/")
def ready_for_payment_view(request):
    _enforce_internal_invoice_access(request)
    invoices = scope_invoices_queryset(
        SupplierInvoice.objects.filter(status=SupplierInvoice.STATUS_READY_FOR_PAYMENT),
        request.user,
    ).order_by("-created_at")
    return render(request, "pages/invoices/ready_list.html", {"invoices": invoices})


@login_required(login_url="/login/")
def pay_invoice_view(request, invoice_id):
    _enforce_internal_invoice_access(
        request, allowed_roles=[Role.FINANCE_AP, Role.SUPER_ADMIN, "FINANCE_AP", "SUPER_ADMIN"]
    )
    invoice_uuid = parse_uuid_or_404(invoice_id, label="Invoice")
    invoice = get_object_or_404(
        scope_invoices_queryset(SupplierInvoice.objects.all(), request.user), id=invoice_uuid
    )
    if request.method == "POST":
        payment_reference = request.POST.get("payment_reference", "").strip()
        payment_method = request.POST.get("payment_method", "ACH_TRANSFER").strip()
        payment_date = request.POST.get("payment_date", "").strip() or None

        try:
            payment_reference = validate_payment_reference(payment_reference)
            mark_invoice_paid_service(
                invoice=invoice,
                user=request.user,
                payment_reference=payment_reference,
                payment_method=payment_method,
                payment_date=payment_date,
            )
            messages.success(
                request, f"Invoice {invoice.invoice_number} successfully marked as PAID."
            )
        except ValidationError as ve:
            if hasattr(ve, "messages") and ve.messages:
                err_msg = " ".join(str(m) for m in ve.messages)
            elif hasattr(ve, "message"):
                err_msg = ve.message
            else:
                err_msg = str(ve).strip("[]'\"")
            messages.error(request, f"Payment Validation Error: {err_msg}")
        except Exception as e:
            messages.error(request, f"Error paying invoice: {str(e)}")

    return redirect("ready_list")


@login_required(login_url="/login/")
def approve_invoice_view(request, invoice_id):
    """
    Finance approval action:
    Formally approves a matched invoice, queuing it for payment disbursement.
    """
    _enforce_internal_invoice_access(
        request, allowed_roles=[Role.FINANCE_AP, Role.SUPER_ADMIN, "FINANCE_AP", "SUPER_ADMIN"]
    )
    invoice_uuid = parse_uuid_or_404(invoice_id, label="Invoice")
    invoice = get_object_or_404(
        scope_invoices_queryset(SupplierInvoice.objects.all(), request.user), id=invoice_uuid
    )
    if request.method == "POST":
        notes = request.POST.get("approval_notes", "").strip()
        try:
            approve_supplier_invoice_service(
                invoice=invoice,
                user=request.user,
                notes=notes,
            )
            messages.success(
                request, f"Invoice {invoice.invoice_number} approved and ready for payment."
            )
        except ValidationError as ve:
            messages.error(
                request, f"Approval Failed: {ve.message if hasattr(ve, 'message') else str(ve)}"
            )
        except Exception as e:
            messages.error(request, f"Approval Error: {str(e)}")
    return redirect("invoice_detail", invoice_id=invoice.id)


@login_required(login_url="/login/")
def reject_invoice_view(request, invoice_id):
    """
    Finance rejection action:
    Rejects an invoice with a mandatory reason.
    """
    _enforce_internal_invoice_access(
        request, allowed_roles=[Role.FINANCE_AP, Role.SUPER_ADMIN, "FINANCE_AP", "SUPER_ADMIN"]
    )
    invoice_uuid = parse_uuid_or_404(invoice_id, label="Invoice")
    invoice = get_object_or_404(
        scope_invoices_queryset(SupplierInvoice.objects.all(), request.user), id=invoice_uuid
    )
    if request.method == "POST":
        rejection_reason = request.POST.get("rejection_reason", "").strip()
        if not rejection_reason:
            messages.error(request, "A reason/justification is required to reject an invoice.")
            return redirect("invoice_detail", invoice_id=invoice.id)
        try:
            reject_supplier_invoice_service(
                invoice=invoice,
                user=request.user,
                rejection_reason=rejection_reason,
            )
            messages.warning(request, f"Invoice {invoice.invoice_number} has been rejected.")
        except ValidationError as ve:
            messages.error(
                request, f"Rejection Failed: {ve.message if hasattr(ve, 'message') else str(ve)}"
            )
        except Exception as e:
            messages.error(request, f"Rejection Error: {str(e)}")
    return redirect("invoice_detail", invoice_id=invoice.id)


@login_required(login_url="/login/")
def request_correction_view(request, invoice_id):
    """
    Finance correction request action:
    Requests vendor corrections on an invoice with mandatory instructions.
    """
    _enforce_internal_invoice_access(
        request, allowed_roles=[Role.FINANCE_AP, Role.SUPER_ADMIN, "FINANCE_AP", "SUPER_ADMIN"]
    )
    invoice_uuid = parse_uuid_or_404(invoice_id, label="Invoice")
    invoice = get_object_or_404(
        scope_invoices_queryset(SupplierInvoice.objects.all(), request.user), id=invoice_uuid
    )
    if request.method == "POST":
        correction_notes = request.POST.get("correction_notes", "").strip()
        if not correction_notes:
            messages.error(request, "Correction instructions/notes are required.")
            return redirect("invoice_detail", invoice_id=invoice.id)
        try:
            request_invoice_correction_service(
                invoice=invoice,
                user=request.user,
                correction_notes=correction_notes,
            )
            messages.info(
                request,
                f"Correction requested for invoice {invoice.invoice_number}. Vendor has been notified.",
            )
        except ValidationError as ve:
            messages.error(
                request,
                f"Correction Request Failed: {ve.message if hasattr(ve, 'message') else str(ve)}",
            )
        except Exception as e:
            messages.error(request, f"Error: {str(e)}")
    return redirect("invoice_detail", invoice_id=invoice.id)


@login_required(login_url="/login/")
def create_invoice_view(request):
    _enforce_internal_invoice_access(
        request,
        allowed_roles=[Role.FINANCE_AP, Role.SUPER_ADMIN, "FINANCE_AP", "SUPER_ADMIN"],
    )
    scoped_org = (
        getattr(request.user, "effective_organization", None)
        if not (
            getattr(request.user, "is_superuser", False)
            and not getattr(request.user, "organization_id", None)
        )
        else None
    )
    vendors = Vendor.objects.filter(status="ACTIVE")
    if scoped_org:
        vendors = vendors.filter(organization=scoped_org)
    elif not getattr(request.user, "is_superuser", False):
        vendors = vendors.none()
    vendors = vendors.order_by("legal_name")

    pos = PurchaseOrder.objects.filter(
        status__in=["ISSUED", "PARTIAL_RECEIPT", "ACKNOWLEDGED"]
    ).select_related("vendor")
    if scoped_org:
        pos = pos.filter(
            Q(cost_center__department__organization=scoped_org)
            | Q(requisition__department__organization=scoped_org)
            | Q(vendor__organization=scoped_org)
        )
    elif not getattr(request.user, "is_superuser", False):
        pos = pos.none()
    pos = pos.order_by("-created_at")

    form_data = {}

    if request.method == "POST":
        vendor_id = request.POST.get("vendor_id", "").strip()
        po_id = request.POST.get("po_id", "").strip()
        invoice_number = request.POST.get("invoice_number", "").strip()
        invoice_date = request.POST.get("invoice_date", "").strip()
        due_date = request.POST.get("due_date", "").strip()
        notes = request.POST.get("notes", "").strip()
        qty_raw = request.POST.get("quantity", "").strip()
        price_raw = request.POST.get("unit_price", "").strip()

        form_data = {
            "vendor_id": vendor_id,
            "po_id": po_id,
            "invoice_number": invoice_number,
            "invoice_date": invoice_date,
            "due_date": due_date,
            "notes": notes,
            "quantity": qty_raw,
            "unit_price": price_raw,
        }

        # 1. Required field validations
        if not vendor_id:
            messages.error(request, "Please select a Supplier / Vendor.")
            return render(
                request,
                "pages/invoices/create.html",
                {"vendors": vendors, "pos": pos, "form_data": form_data},
            )

        if not po_id:
            messages.error(request, "Please select a Linked Purchase Order.")
            return render(
                request,
                "pages/invoices/create.html",
                {"vendors": vendors, "pos": pos, "form_data": form_data},
            )

        if not invoice_number:
            messages.error(request, "Invoice Number is required.")
            return render(
                request,
                "pages/invoices/create.html",
                {"vendors": vendors, "pos": pos, "form_data": form_data},
            )

        # BUG-007: Strict input format validation for Invoice Number
        try:
            invoice_number = validate_invoice_number(invoice_number)
        except ValidationError as ve:
            err_msg = ve.message if hasattr(ve, "message") else str(ve).strip("[]'\"")
            messages.error(request, f"Invoice Number Validation Error: {err_msg}")
            return render(
                request,
                "pages/invoices/create.html",
                {"vendors": vendors, "pos": pos, "form_data": form_data},
            )

        if not invoice_date:
            messages.error(request, "Invoice Date is required.")
            return render(
                request,
                "pages/invoices/create.html",
                {"vendors": vendors, "pos": pos, "form_data": form_data},
            )

        today_iso = timezone.now().date().isoformat()
        if invoice_date > today_iso:
            messages.error(
                request,
                "Invoice Date cannot be in the future. Please select today or an earlier date.",
            )
            return render(
                request,
                "pages/invoices/create.html",
                {"vendors": vendors, "pos": pos, "form_data": form_data},
            )

        if not due_date:
            messages.error(request, "Payment Due Date is required.")
            return render(
                request,
                "pages/invoices/create.html",
                {"vendors": vendors, "pos": pos, "form_data": form_data},
            )

        if due_date < invoice_date:
            messages.error(request, "Payment Due Date cannot be earlier than Invoice Date.")
            return render(
                request,
                "pages/invoices/create.html",
                {"vendors": vendors, "pos": pos, "form_data": form_data},
            )

        # 2. Count / Quantity validations: cannot be zero or negative
        try:
            quantity = Decimal(qty_raw)
        except Exception:
            messages.error(request, "Total Quantity Billed must be a valid numeric count.")
            return render(
                request,
                "pages/invoices/create.html",
                {"vendors": vendors, "pos": pos, "form_data": form_data},
            )

        if quantity <= Decimal("0.00"):
            messages.error(
                request,
                "Total Quantity Billed must be greater than zero. The count cannot be less than zero or negative.",
            )
            return render(
                request,
                "pages/invoices/create.html",
                {"vendors": vendors, "pos": pos, "form_data": form_data},
            )

        # 3. Unit Price validation: cannot be negative
        try:
            unit_price = Decimal(price_raw)
        except Exception:
            messages.error(request, "Unit Price must be a valid numeric amount.")
            return render(
                request,
                "pages/invoices/create.html",
                {"vendors": vendors, "pos": pos, "form_data": form_data},
            )

        if unit_price < Decimal("0.00"):
            messages.error(request, "Unit Price cannot be less than zero or negative.")
            return render(
                request,
                "pages/invoices/create.html",
                {"vendors": vendors, "pos": pos, "form_data": form_data},
            )

        try:
            vendor = get_object_or_404(Vendor, id=vendor_id)
            po = get_object_or_404(PurchaseOrder, id=po_id)

            if po.vendor_id != vendor.id:
                messages.error(
                    request,
                    f"Purchase Order {po.po_number} does not belong to vendor '{vendor.legal_name}'.",
                )
                return render(
                    request,
                    "pages/invoices/create.html",
                    {"vendors": vendors, "pos": pos, "form_data": form_data},
                )

            if not po.lines.exists():
                messages.error(
                    request,
                    f"Purchase Order {po.po_number} has no line items and cannot be invoiced.",
                )
                return render(
                    request,
                    "pages/invoices/create.html",
                    {"vendors": vendors, "pos": pos, "form_data": form_data},
                )

            po_line = po.lines.first()

            line_items = [
                {
                    "po_line": po_line,
                    "quantity": quantity,
                    "unit_price": unit_price,
                    "item_description": (
                        po_line.item_description if po_line else "Manual Entry Item"
                    ),
                }
            ]

            invoice = create_supplier_invoice_service(
                vendor=vendor,
                po=po,
                invoice_number=invoice_number,
                invoice_date=invoice_date,
                due_date=due_date,
                line_items=line_items,
                notes=notes,
                created_by_user=request.user,
            )

            run_3_way_match_service(invoice=invoice, user=request.user)
            messages.success(request, f"Invoice {invoice_number} successfully created and matched.")
            return redirect("invoices_list")

        except ValidationError as ve:
            if hasattr(ve, "message_dict") and ve.message_dict:
                messages_list = []
                for field, field_errs in ve.message_dict.items():
                    field_label = (
                        field.replace("_", " ").title()
                        if field != "__all__"
                        else "Validation Error"
                    )
                    for err in field_errs:
                        messages_list.append(f"{field_label}: {err}")
                err_msg = " ".join(messages_list)
            elif hasattr(ve, "messages") and ve.messages:
                err_msg = " ".join(str(m) for m in ve.messages)
            elif hasattr(ve, "message"):
                err_msg = ve.message
            else:
                err_msg = str(ve).strip("[]'\"")
            messages.error(request, err_msg)
            return render(
                request,
                "pages/invoices/create.html",
                {"vendors": vendors, "pos": pos, "form_data": form_data},
            )
        except Exception as e:
            logger.exception("Unexpected error while creating supplier invoice")
            err_msg = str(e).strip("[]'\"")
            if not err_msg:
                err_msg = "Please check your inputs and try again."
            messages.error(request, f"Failed to create invoice: {err_msg}")
            return render(
                request,
                "pages/invoices/create.html",
                {"vendors": vendors, "pos": pos, "form_data": form_data},
            )

    return render(
        request,
        "pages/invoices/create.html",
        {"vendors": vendors, "pos": pos, "form_data": form_data},
    )


@login_required(login_url="/login/")
def finance_receipt_detail_view(request, grn_id):
    """GRN detail view for Finance users - shows Goods Receipt Note details
    appropriate for finance/AP context when accessed from invoice detail page."""
    _enforce_internal_invoice_access(
        request, allowed_roles=[Role.FINANCE_AP, Role.SUPER_ADMIN, "FINANCE_AP", "SUPER_ADMIN"]
    )
    grn_uuid = parse_uuid_or_404(grn_id, label="Goods receipt")
    grn_qs = GoodsReceipt.objects.select_related(
        "po__vendor", "po__cost_center", "received_by"
    ).prefetch_related("lines__po_line", "lines__inspection__inspected_by", "lines__rejections")
    from apps.organization.selectors import resolve_user_scope_organization

    scoped_org = resolve_user_scope_organization(request.user)
    if scoped_org:
        grn_qs = grn_qs.filter(
            Q(po__cost_center__department__organization=scoped_org)
            | Q(po__requisition__department__organization=scoped_org)
        )
    grn = get_object_or_404(grn_qs, id=grn_uuid)
    from apps.audit.models import AuditLog

    line_ids = [str(line.id) for line in grn.lines.all()]
    rej_ids = [str(rej.id) for line in grn.lines.all() for rej in line.rejections.all()]
    audit_logs = (
        AuditLog.objects.filter(
            Q(target_model="GoodsReceipt", target_object_id=str(grn.id))
            | Q(target_model="ReceiptLine", target_object_id__in=line_ids)
            | Q(target_model="RejectionRecord", target_object_id__in=rej_ids)
        )
        .select_related("actor")
        .order_by("-timestamp")
    )

    # Get the associated invoice from the GRN's PO — may not exist yet if
    # the vendor hasn't submitted an invoice or the PO has multiple invoices.
    invoice = SupplierInvoice.objects.filter(po=grn.po).select_related("vendor").first()

    # Determine 3-way match status for display (only when invoice exists)
    has_open_exception = False
    match_status = "NO_INVOICE"
    if invoice:
        has_open_exception = invoice.exceptions.filter(status=MatchException.STATUS_OPEN).exists()
        match_status = (
            "EXCEPTION_OPEN"
            if has_open_exception
            else "MATCHING" if invoice.status == "MATCHING" else "MATCHED"
        )

    return render(
        request,
        "pages/invoices/finance_grn_detail.html",
        {
            "grn": grn,
            "po": grn.po,
            "invoice": invoice,  # may be None — template must guard before using .id
            "lines": grn.lines.all(),
            "audit_logs": audit_logs,
            "is_finance": True,
            "match_status": match_status,
            "has_open_exception": has_open_exception,
        },
    )
