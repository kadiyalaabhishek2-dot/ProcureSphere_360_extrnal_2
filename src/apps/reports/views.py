import csv
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone

from apps.accounts.models import Role
from apps.audit.models import AuditLog
from apps.reports.models import ExportJob
from apps.reports.services import (
    get_audit_log_report,
    get_po_status_report,
    get_pr_aging_report,
    get_sourcing_cycle_time_report,
)

PROC_REPORT_ROLES = {"PROC_EXEC", "PROCUREMENT_EXECUTIVE", "PROC_MGR", "SUPER_ADMIN"}

AUDIT_REPORT_ROLES = {"AUDITOR", "COMPLIANCE_AUDITOR", "AUDIT", "SUPER_ADMIN", "ADMIN"}

_OPERATIONAL_REPORT_TYPES = frozenset(
    {
        "spend_analytics",
        "pr_aging",
        "sourcing_cycle",
        "sourcing_cycle_time",
        "po_status",
        "receipt_rejection",
        "invoice_exception_aging",
        "contract_expiry",
        "contract_obligation",
        "obligation",
        "supplier_scorecard",
        "supplier_performance",
    }
)
_ALL_REPORT_TYPES = _OPERATIONAL_REPORT_TYPES | {"audit_log"}
_LEGAL_REPORT_TYPES = frozenset(
    {
        "contract_expiry",
        "contract_obligation",
        "obligation",
        "po_status",
        "sourcing_cycle",
        "sourcing_cycle_time",
    }
)
_STORES_REPORT_TYPES = frozenset({"receipt_rejection", "po_status"})

_ROLE_REPORT_HUB_ALLOWLIST = {
    "SUPER_ADMIN": _ALL_REPORT_TYPES,
    "ADMIN": _ALL_REPORT_TYPES,
    "AUDITOR": _ALL_REPORT_TYPES,
    "COMPLIANCE_AUDITOR": _ALL_REPORT_TYPES,
    "AUDIT": _ALL_REPORT_TYPES,
    "PROC_MGR": _OPERATIONAL_REPORT_TYPES,
    "PROCUREMENT_MANAGER": _OPERATIONAL_REPORT_TYPES,
    "MANAGER": _OPERATIONAL_REPORT_TYPES,
    "PROC_EXEC": _OPERATIONAL_REPORT_TYPES,
    "PROCUREMENT_EXECUTIVE": _OPERATIONAL_REPORT_TYPES,
    "FINANCE_AP": _OPERATIONAL_REPORT_TYPES,
    "FINANCE": _OPERATIONAL_REPORT_TYPES,
    "LEGAL_MGR": _LEGAL_REPORT_TYPES,
    "LEGAL_MANAGER": _LEGAL_REPORT_TYPES,
    "LEGAL": _LEGAL_REPORT_TYPES,
    "STORES_RECEIVER": _STORES_REPORT_TYPES,
    "STORES": _STORES_REPORT_TYPES,
}


def _require_reports_hub_access(request) -> tuple[str, frozenset[str]]:
    """Enforce backend role allowlist on the Reports & Exports hub and return allowed report types."""
    role_code = _get_role_code(request.user)
    if getattr(request.user, "is_vendor", False) or role_code in (
        Role.VENDOR_USER,
        "VENDOR_USER",
        "VENDOR",
    ):
        raise PermissionDenied(
            "External vendor users are not authorized to access internal reports."
        )
    if getattr(request.user, "is_superuser", False):
        return role_code or "SUPER_ADMIN", _ALL_REPORT_TYPES
    allowed_types = _ROLE_REPORT_HUB_ALLOWLIST.get(role_code)
    if allowed_types is None:
        raise PermissionDenied("Your role does not have access to the enterprise reports hub.")
    return role_code, allowed_types


REPORT_PAGE_SIZE = 10
REPORT_ALLOWED_PAGE_SIZES = (5, 10, 20, 50)


def _resolve_report_page_size(request, default=REPORT_PAGE_SIZE) -> int:
    raw = (request.GET.get("per_page") or "").strip()
    if raw.isdigit():
        parsed = int(raw)
        if parsed in REPORT_ALLOWED_PAGE_SIZES:
            return parsed
    return default


def _paginate_report_rows(request, rows, filter_keys=("q", "status"), per_page=None):
    """Paginate report rows while preserving active GET filter and page-size query params."""
    resolved_size = per_page or _resolve_report_page_size(request)
    page_obj = Paginator(rows, resolved_size).get_page(request.GET.get("page"))
    params = {}
    for key in filter_keys:
        val = (request.GET.get(key) or "").strip()
        if val:
            params[key] = val
    if resolved_size != REPORT_PAGE_SIZE:
        params["per_page"] = str(resolved_size)
    return page_obj, page_obj.object_list, urlencode(params), resolved_size


def _get_role_code(user):
    if getattr(user, "is_superuser", False):
        return "SUPER_ADMIN"
    role_code = getattr(user, "role_code", None) or (
        user.role.code if getattr(user, "role", None) else ""
    )
    return str(role_code or "").upper()


def _resolve_base_layout(role_code):
    """



    Resolve role-specific base layout so all workspaces retain their designated sidebar.



    Procurement executive uses base.html (which embeds proc_exec_sidebar.html).



    All other roles use their respective layout with dedicated sidebar.



    """

    if role_code in ("PROC_EXEC", "PROCUREMENT_EXECUTIVE"):

        return "base.html"

    if role_code in ("FINANCE_AP", "FINANCE"):

        return "layouts/finance_base.html"

    if role_code in ("SUPER_ADMIN", "ADMIN"):

        return "layouts/superadmin_base.html"

    if role_code in ("AUDITOR", "COMPLIANCE_AUDITOR", "AUDIT"):

        return "audit/base_auditor.html"

    if role_code in ("LEGAL_MGR", "LEGAL_MANAGER", "LEGAL"):

        return "layouts/legal_base.html"

    if role_code in ("STORES_RECEIVER", "STORES"):

        return "layouts/stores_base.html"

    if role_code in ("DEPT_APPROVER", "APPROVER"):

        return "layouts/approver_base.html"

    if role_code in ("REQUESTER",):

        return "layouts/requester_base.html"

    if role_code in ("PROCUREMENT_MANAGER", "PROC_MGR", "MANAGER"):

        return "manager/base_manager.html"

    if role_code in ("VENDOR_USER", "VENDOR"):

        return "layouts/vendor_base.html"

    return "layouts/finance_base.html"


def _require_proc_report_access(request):

    role_code = _get_role_code(request.user)

    if role_code not in PROC_REPORT_ROLES:

        raise PermissionDenied("You do not have access to procurement reports.")

    return role_code


def _csv_response(filename, fieldnames, rows):

    response = HttpResponse(content_type="text/csv")

    response["Content-Disposition"] = f'attachment; filename="{filename}"'

    writer = csv.DictWriter(response, fieldnames=fieldnames)

    writer.writeheader()

    for row in rows:

        writer.writerow({f: row.get(f, "") for f in fieldnames})

    return response


@login_required(login_url="/login/")
def dashboard_view(request):

    role_code, allowed_report_types = _require_reports_hub_access(request)

    from datetime import timedelta

    from django.db.models import Q

    stale_cutoff = timezone.now() - timedelta(minutes=3)
    # Clean up stale/abandoned processing jobs older than 3 minutes so they don't spin indefinitely
    ExportJob.objects.filter(
        requested_by=request.user,
        status__in=[ExportJob.STATUS_PENDING, ExportJob.STATUS_PROCESSING],
        created_at__lt=stale_cutoff,
    ).filter(Q(result_file="") | Q(result_file__isnull=True)).update(
        status=ExportJob.STATUS_FAILED, error_message="Export processing timed out."
    )

    jobs = list(ExportJob.objects.filter(requested_by=request.user).order_by("-created_at")[:20])

    from apps.reports.services import generate_export_job_service

    for j in jobs:
        if j.status in [ExportJob.STATUS_PENDING, ExportJob.STATUS_PROCESSING]:
            if not j.result_file:
                try:
                    generate_export_job_service(j.id)
                    j.refresh_from_db()
                except Exception as e:
                    j.status = ExportJob.STATUS_FAILED
                    j.error_message = str(e)
                    try:
                        j.save(update_fields=["status", "error_message", "updated_at"])
                    except Exception:
                        pass
            elif j.created_at < stale_cutoff:
                j.status = ExportJob.STATUS_COMPLETED
                try:
                    j.save(update_fields=["status", "updated_at"])
                except Exception:
                    pass

    reports = [
        {
            "id": "spend_analytics",
            "name": "Spend Analytics",
            "desc": "Spend by cost center and period",
        },
        {
            "id": "pr_aging",
            "name": "PR Approval Aging",
            "desc": "Requisition cycle times and pending approver bottlenecks",
        },
        {
            "id": "sourcing_cycle",
            "name": "Sourcing Cycle Time",
            "desc": "RFQ/RFP duration and supplier participation",
        },
        {
            "id": "po_status",
            "name": "PO Status & Lifecycle Register",
            "desc": "Purchase order status, amendments, and delivery schedule progression",
        },
        {
            "id": "receipt_rejection",
            "name": "Receipt, Rejection & Delivery Performance",
            "desc": "Goods receipt intake, quality rejection rates, and vendor on-time delivery metrics",
        },
        {
            "id": "invoice_exception_aging",
            "name": "Match Exception Aging",
            "desc": "Aging report of open 3-way match exceptions",
        },
        {
            "id": "contract_expiry",
            "name": "Contract Expiry Pipeline",
            "desc": "Upcoming contract expirations within 30/60/90 days",
        },
        {
            "id": "contract_obligation",
            "name": "Contract Obligation Register",
            "desc": "Track upcoming, overdue, and fulfilled legal obligations",
        },
        {
            "id": "supplier_scorecard",
            "name": "Supplier Scorecard Export",
            "desc": "Comprehensive weighted scorecards for vendor review",
        },
        {
            "id": "audit_log",
            "name": "Audit Trail Register",
            "desc": "Chronological system change trail and security events",
        },
    ]

    reports = [r for r in reports if r["id"] in allowed_report_types]

    if not (getattr(request.user, "is_superuser", False) or role_code in AUDIT_REPORT_ROLES):
        reports = [r for r in reports if r["id"] != "audit_log"]

    if (
        request.path.startswith("/superadmin/")
        or getattr(request.user, "is_superuser", False)
        or role_code in ("SUPER_ADMIN", "ADMIN")
    ):
        base_layout = "layouts/superadmin_base.html"
    else:
        base_layout = _resolve_base_layout(role_code)

    return render(
        request,
        "pages/reports/dashboard.html",
        {
            "jobs": jobs,
            "reports": reports,
            "base_layout": base_layout,
            "role_code": role_code,
        },
    )


# Aliases so both URL names work


reports_hub_view = dashboard_view


@login_required(login_url="/login/")
def generate_view(request):

    role_code, allowed_report_types = _require_reports_hub_access(request)

    next_url = (
        request.POST.get("next")
        or request.GET.get("next")
        or request.META.get("HTTP_REFERER")
        or ""
    )
    if not next_url or not next_url.startswith("/") or "/login" in next_url:
        next_url = (
            "/superadmin/reports/"
            if role_code in ("SUPER_ADMIN", "ADMIN") or getattr(request.user, "is_superuser", False)
            else "reports_hub"
        )

    if request.method == "POST":

        from apps.reports.services import REPORT_DISPATCHER

        report_type = (request.POST.get("report_type") or "").strip()

        format_type = (request.POST.get("format_type") or "CSV").strip().upper()

        if not report_type or report_type not in REPORT_DISPATCHER:
            messages.error(request, "Please select a valid report module.")
            return redirect(next_url)

        if format_type not in ("CSV", "XLSX", "PDF"):
            messages.error(request, "Please select a valid export format (CSV, XLSX, or PDF).")
            return redirect(next_url)

        if report_type == "audit_log" and not (
            getattr(request.user, "is_superuser", False) or role_code in AUDIT_REPORT_ROLES
        ):
            raise PermissionDenied(
                "Only Compliance Auditors and Super Admins can export Audit Trail reports."
            )

        if report_type not in allowed_report_types:
            raise PermissionDenied(
                f"Your role is not authorized to generate '{report_type}' reports."
            )

        job = ExportJob.objects.create(
            report_type=report_type, export_format=format_type, requested_by=request.user
        )

        # Generate report synchronously so it is immediately ready for download without worker delay
        try:
            from apps.reports.services import generate_export_job_service

            generate_export_job_service(job.id)
            messages.success(
                request,
                f"{report_type.replace('_', ' ').title()} ({format_type}) report generated successfully.",
            )
        except Exception as err:
            job.status = ExportJob.STATUS_FAILED
            job.error_message = str(err)
            try:
                job.save(update_fields=["status", "error_message", "updated_at"])
            except Exception:
                pass
            messages.error(request, f"Error generating report: {str(err)}")

        return redirect(next_url)

    return redirect(next_url)


@login_required(login_url="/login/")
def proc_exec_pr_aging_view(request):
    """PR Aging — approval aging & bottlenecks for the Procurement Executive workspace."""

    role_code = _require_proc_report_access(request)

    base_layout = _resolve_base_layout(role_code)

    rows = get_pr_aging_report()

    q = (request.GET.get("q") or "").strip().lower()

    status_filter = (request.GET.get("status") or "").strip().upper()

    if q:

        rows = [
            r
            for r in rows
            if q in str(r.get("pr_number", "")).lower()
            or q in str(r.get("title", "")).lower()
            or q in str(r.get("department", "")).lower()
        ]

    if status_filter:

        rows = [r for r in rows if str(r.get("status", "")).upper() == status_filter]

    under_3 = sum(1 for r in rows if (r.get("age_days") or 0) < 3)

    btw_3_7 = sum(1 for r in rows if 3 <= (r.get("age_days") or 0) <= 7)

    over_7 = sum(1 for r in rows if (r.get("age_days") or 0) > 7)

    if request.GET.get("export") == "csv":

        fieldnames = [
            "pr_number",
            "title",
            "department",
            "cost_center",
            "status",
            "total_amount",
            "created_at",
            "age_days",
        ]

        return _csv_response("pr_aging_report.csv", fieldnames, rows)

    statuses = sorted({str(r.get("status", "")) for r in rows if r.get("status")})
    total_rows = len(rows)
    page_obj, page_rows, querystring, per_page = _paginate_report_rows(request, rows)

    return render(
        request,
        "pages/reports/proc_exec_pr_aging.html",
        {
            "rows": page_rows,
            "page_obj": page_obj,
            "querystring": querystring,
            "per_page": per_page,
            "per_page_choices": list(REPORT_ALLOWED_PAGE_SIZES),
            "total": total_rows,
            "under_3": under_3,
            "btw_3_7": btw_3_7,
            "over_7": over_7,
            "statuses": statuses,
            "q": request.GET.get("q", ""),
            "status_filter": request.GET.get("status", ""),
            "base_layout": base_layout,
            "role_code": role_code,
        },
    )


@login_required(login_url="/login/")
def proc_exec_sourcing_cycle_view(request):
    """Sourcing Cycle — RFQ/RFP duration and supplier participation."""

    role_code = _require_proc_report_access(request)

    base_layout = _resolve_base_layout(role_code)

    rows = get_sourcing_cycle_time_report()

    q = (request.GET.get("q") or "").strip().lower()

    status_filter = (request.GET.get("status") or "").strip().upper()

    if q:

        rows = [
            r
            for r in rows
            if q in str(r.get("event_number", "")).lower() or q in str(r.get("title", "")).lower()
        ]

    if status_filter:

        rows = [r for r in rows if str(r.get("status", "")).upper() == status_filter]

    from datetime import datetime

    cycles = []

    for r in rows:

        try:

            start = datetime.strptime(str(r.get("start_date", "")), "%Y-%m-%d").date()

            end = datetime.strptime(str(r.get("end_date", "")), "%Y-%m-%d").date()

            cycles.append((end - start).days)

        except (ValueError, TypeError):

            continue

    avg_cycle_days = round(sum(cycles) / len(cycles), 1) if cycles else 0

    total_invited = sum(int(r.get("invited_vendors") or 0) for r in rows)

    total_bids = sum(int(r.get("submitted_bids") or 0) for r in rows)

    bid_rate = round((total_bids / total_invited * 100) if total_invited else 0, 1)

    if request.GET.get("export") == "csv":

        fieldnames = [
            "event_number",
            "title",
            "event_type",
            "status",
            "invited_vendors",
            "submitted_bids",
            "start_date",
            "end_date",
        ]

        return _csv_response("sourcing_cycle_report.csv", fieldnames, rows)

    statuses = sorted({str(r.get("status", "")) for r in rows if r.get("status")})
    total_rows = len(rows)
    page_obj, page_rows, querystring, per_page = _paginate_report_rows(request, rows)

    return render(
        request,
        "pages/reports/proc_exec_sourcing_cycle.html",
        {
            "rows": page_rows,
            "page_obj": page_obj,
            "querystring": querystring,
            "per_page": per_page,
            "per_page_choices": list(REPORT_ALLOWED_PAGE_SIZES),
            "total": total_rows,
            "avg_cycle_days": avg_cycle_days,
            "total_invited": total_invited,
            "total_bids": total_bids,
            "bid_rate": bid_rate,
            "statuses": statuses,
            "q": request.GET.get("q", ""),
            "status_filter": request.GET.get("status", ""),
            "base_layout": base_layout,
            "role_code": role_code,
        },
    )


@login_required(login_url="/login/")
def proc_exec_po_status_view(request):
    """PO Status — open / partial / closed purchase order status."""

    role_code = _require_proc_report_access(request)

    base_layout = _resolve_base_layout(role_code)

    rows = get_po_status_report()

    q = (request.GET.get("q") or "").strip().lower()

    status_filter = (request.GET.get("status") or "").strip().upper()

    if q:

        rows = [
            r
            for r in rows
            if q in str(r.get("po_number", "")).lower() or q in str(r.get("vendor", "")).lower()
        ]

    if status_filter:

        rows = [r for r in rows if str(r.get("status", "")).upper() == status_filter]

    groups = {}

    for r in rows:

        key = str(r.get("status", "UNKNOWN")).upper()

        groups[key] = groups.get(key, 0) + 1

    if request.GET.get("export") == "csv":

        fieldnames = [
            "po_number",
            "version",
            "vendor",
            "cost_center",
            "status",
            "total_amount",
            "acknowledged_at",
        ]

        return _csv_response("po_status_report.csv", fieldnames, rows)

    statuses = sorted({str(r.get("status", "")) for r in rows if r.get("status")})
    total_rows = len(rows)
    page_obj, page_rows, querystring, per_page = _paginate_report_rows(request, rows)

    return render(
        request,
        "pages/reports/proc_exec_po_status.html",
        {
            "rows": page_rows,
            "page_obj": page_obj,
            "querystring": querystring,
            "per_page": per_page,
            "per_page_choices": list(REPORT_ALLOWED_PAGE_SIZES),
            "total": total_rows,
            "groups": groups,
            "statuses": statuses,
            "q": request.GET.get("q", ""),
            "status_filter": request.GET.get("status", ""),
            "base_layout": base_layout,
            "role_code": role_code,
        },
    )


PROCUREMENT_AUDIT_MODELS = {
    "PurchaseRequisition",
    "PRLine",
    "SourcingEvent",
    "BidInvite",
    "VendorBid",
    "BidLine",
    "BidEvaluation",
    "Clarification",
    "AwardDecision",
    "PurchaseOrder",
    "POLine",
    "POAmendment",
    "Vendor",
    "VendorContact",
    "VendorDocument",
    "VendorRiskRecord",
}


@login_required(login_url="/login/")
def proc_exec_audit_report_view(request):
    """Immutable Audit Report - append-only audit trail."""
    role_code = _get_role_code(request.user)
    if not (
        request.user.is_superuser
        or role_code in [Role.SUPER_ADMIN, Role.AUDITOR, "SUPER_ADMIN", "AUDITOR"]
    ):
        raise PermissionDenied("Audit report is strictly restricted to Auditor and Super Admin.")

    base_layout = _resolve_base_layout(role_code)

    logs_qs = (
        AuditLog.objects.select_related("actor")
        .filter(target_model__in=sorted(PROCUREMENT_AUDIT_MODELS))
        .order_by("-timestamp")[:200]
    )

    q = (request.GET.get("q") or "").strip().lower()

    action_filter = (request.GET.get("action") or "").strip().upper()

    rows = []

    for log in logs_qs:

        actor_email = log.actor.email if log.actor else "System"

        row = {
            "audit_id": str(log.id),
            "timestamp": log.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
            "actor": actor_email,
            "action": log.action,
            "target_model": log.target_model,
            "target_object_id": log.target_object_id,
        }

        rows.append(row)

    if q:

        rows = [
            r
            for r in rows
            if q in r["target_model"].lower()
            or q in r["target_object_id"].lower()
            or q in r["actor"].lower()
            or q in r["audit_id"].lower()
        ]

    if action_filter:

        rows = [r for r in rows if r["action"].upper() == action_filter]

    if request.GET.get("export") == "csv":

        # Export reuses the audited report service shape (direct download for speed).

        _ = get_audit_log_report()

        fieldnames = [
            "audit_id",
            "timestamp",
            "actor",
            "action",
            "target_model",
            "target_object_id",
        ]

        return _csv_response("immutable_audit_report.csv", fieldnames, rows)

    actions = sorted({r["action"] for r in rows})
    total_rows = len(rows)
    page_obj, page_rows, querystring, per_page = _paginate_report_rows(
        request, rows, filter_keys=("q", "action")
    )

    return render(
        request,
        "pages/reports/proc_exec_audit_report.html",
        {
            "rows": page_rows,
            "page_obj": page_obj,
            "querystring": querystring,
            "per_page": per_page,
            "per_page_choices": list(REPORT_ALLOWED_PAGE_SIZES),
            "total": total_rows,
            "actions": actions,
            "q": request.GET.get("q", ""),
            "action_filter": request.GET.get("action", ""),
            "base_layout": base_layout,
            "role_code": role_code,
        },
    )
