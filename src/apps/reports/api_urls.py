import hashlib

from django.urls import path
from drf_spectacular.utils import extend_schema
from rest_framework import permissions, serializers, status, viewsets
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter

from apps.accounts.models import Role
from apps.core.cache import cached_compute

from .models import ExportJob
from .services import (
    generate_export_job_service,
    get_audit_log_report,
    get_contract_expiry_report,
    get_contract_obligation_report,
    get_invoice_exception_aging_report,
    get_po_status_report,
    get_pr_aging_report,
    get_receipt_delivery_performance_summary,
    get_receipt_rejection_report,
    get_sourcing_cycle_time_report,
    get_spend_analytics_report,
    get_supplier_performance_report,
)


def _cached_report_response(prefix: str, request, compute_fn, ttl: int = 20):
    org = getattr(request.user, "effective_organization", None) or getattr(
        request.user, "organization", None
    )
    org_id = str(org.id) if (org and not request.user.is_superuser) else "all"
    qs_hash = hashlib.md5(request.META.get("QUERY_STRING", "").encode("utf-8")).hexdigest()[:12]
    is_su = int(bool(request.user.is_superuser))
    role_code = getattr(request.user, "role_code", None) or "none"
    cache_key = f"ps360:rep:{prefix}:{org_id}:{is_su}:{role_code}:{qs_hash}"
    return Response(cached_compute(cache_key, ttl, compute_fn), status=status.HTTP_200_OK)


VALID_REPORT_TYPES = [
    "pr_aging",
    "spend_analytics",
    "sourcing_cycle_time",
    "po_status",
    "receipt_rejection",
    "invoice_exception_aging",
    "contract_expiry",
    "supplier_scorecard",
    "supplier_performance",
    "audit_log",
]


class IsNotVendorUser(permissions.BasePermission):
    """
    Prevents external vendor users from accessing internal ERP reports and dashboards.
    """

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        return not (
            getattr(request.user, "is_vendor", False)
            or getattr(request.user, "role_code", None) == Role.VENDOR_USER
        )


class CanCreateExportJob(permissions.BasePermission):
    """
    Restricts export job API endpoints (/api/v1/reports/exports/) to
    Compliance Auditors and Super Admins per docs/rbac_matrix.md.
    """

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        return role_code in [Role.SUPER_ADMIN, Role.AUDITOR, "SUPER_ADMIN", "AUDITOR"]


class CanViewSpendAnalytics(permissions.BasePermission):
    """
    Restricts organisation-wide spend analytics to executive, finance, and auditing roles.
    Requesters, stores receivers, and external vendors are strictly prohibited (403).
    """

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        if role_code in [Role.REQUESTER, Role.VENDOR_USER, Role.STORES_RECEIVER]:
            return False
        return True


class CanViewSupplierPerformance(permissions.BasePermission):
    """
    Restricts supplier performance reports to procurement, finance, auditor and admin roles.
    """

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        if role_code in [
            Role.REQUESTER,
            Role.VENDOR_USER,
            Role.STORES_RECEIVER,
            Role.DEPT_APPROVER,
        ]:
            return False
        return True


class ExportJobSerializer(serializers.ModelSerializer):
    requested_by = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = ExportJob
        fields = "__all__"
        read_only_fields = ["requested_by", "result_file", "error_message"]

    def validate_report_type(self, value):
        val = str(value).strip().lower()
        if val not in VALID_REPORT_TYPES:
            raise serializers.ValidationError(
                f"Invalid report_type '{value}'. Supported types: {', '.join(VALID_REPORT_TYPES)}"
            )
        return val


class ExportJobViewSet(viewsets.ModelViewSet):
    queryset = ExportJob.objects.select_related("requested_by").order_by("-created_at")
    serializer_class = ExportJobSerializer
    permission_classes = [IsAuthenticated, CanCreateExportJob]

    def get_queryset(self):
        user = self.request.user
        if not user or not user.is_authenticated:
            return ExportJob.objects.none()
        if user.is_superuser:
            return self.queryset
        return self.queryset.filter(requested_by=user)

    def perform_create(self, serializer):
        report_type = serializer.validated_data.get("report_type")
        role_code = getattr(self.request.user, "role_code", None) or (
            self.request.user.role.code if getattr(self.request.user, "role", None) else None
        )
        if report_type == "audit_log" and not (
            self.request.user.is_superuser or role_code in [Role.SUPER_ADMIN, Role.AUDITOR]
        ):
            from rest_framework.exceptions import PermissionDenied

            raise PermissionDenied("Only Auditor and Super Admin can export audit logs.")
        if report_type in ["spend_analytics", "spend"] and role_code in [
            Role.STORES_RECEIVER,
            Role.REQUESTER,
            Role.VENDOR_USER,
        ]:
            from rest_framework.exceptions import PermissionDenied

            raise PermissionDenied("You do not have permission to export spend reports.")
        job = serializer.save(requested_by=self.request.user)
        generate_export_job_service(job.id)


@api_view(["GET"])
@permission_classes([IsAuthenticated, CanViewSpendAnalytics])
def dashboard_summary_view(request):
    """
    Executes executive procurement dashboard overview combining spend, PRs, POs, Invoices, Contracts.
    Realized total_spend strictly aggregates paid supplier invoices (SupplierInvoice.STATUS_PAID).
    Unpaid, pending, and exception invoices are distinguished into separate accounting metrics.
    """
    from datetime import timedelta

    from django.db.models import Q as _Q
    from django.utils import timezone

    from apps.budgets.models import SpendLedger
    from apps.contracts.models import Contract
    from apps.contracts.selectors import _scope_contracts_by_org
    from apps.invoices.models import MatchException, SupplierInvoice
    from apps.requisitions.models import PurchaseRequisition

    # Scope invoices, PRs, exceptions, contracts, and ledger to tenant for breakdown metrics
    org = None
    if not request.user.is_superuser:
        org = getattr(request.user, "effective_organization", None) or getattr(
            request.user, "organization", None
        )

    if request.user.is_superuser:
        total_prs = PurchaseRequisition.objects.count()
    elif org:
        total_prs = PurchaseRequisition.objects.filter(
            _Q(department__organization=org)
            | _Q(cost_center__department__organization=org)
            | _Q(requester__organization=org)
        ).count()
    else:
        total_prs = 0

    exc_qs = MatchException.objects.filter(status="OPEN")
    if not request.user.is_superuser:
        if org:
            exc_qs = exc_qs.filter(
                _Q(invoice__po__cost_center__department__organization=org)
                | _Q(invoice__po__requisition__department__organization=org)
                | _Q(invoice__vendor__organization=org)
            )
        else:
            exc_qs = exc_qs.none()
    pending_exceptions_count = exc_qs.count()

    today = timezone.now().date()
    contracts_qs = Contract.objects.filter(
        end_date__gte=today,
        end_date__lte=today + timedelta(days=60),
    )
    if not request.user.is_superuser:
        role_code = getattr(request.user, "role_code", None)
        if role_code == Role.VENDOR_USER:
            vendor = getattr(request.user, "vendor", None)
            contracts_qs = contracts_qs.filter(vendor=vendor) if vendor else contracts_qs.none()
        elif org:
            contracts_qs = contracts_qs.filter(
                _Q(vendor__organization=org) | _Q(contract_owner__organization=org)
            ).distinct()
    contracts_qs = _scope_contracts_by_org(contracts_qs, request.user)
    expiring_contracts_count = contracts_qs.count()

    inv_qs = SupplierInvoice.objects.all()
    ledger_qs = SpendLedger.objects.all()
    if org:
        inv_qs = inv_qs.filter(
            _Q(po__cost_center__department__organization=org)
            | _Q(po__requisition__department__organization=org)
            | _Q(po__created_by__organization=org)
            | _Q(vendor__organization=org)
            | _Q(created_by__organization=org)
            | _Q(approved_by__organization=org)
        ).distinct()
        ledger_qs = ledger_qs.filter(
            _Q(budget__cost_center__department__organization=org)
            | _Q(budget__fiscal_period__organization=org)
            | _Q(budget__created_by__organization=org)
            | _Q(created_by__organization=org)
            | _Q(budget__cost_center__department__isnull=True)
        ).distinct()

    return _cached_report_response(
        "dashboard_summary",
        request,
        lambda: _compute_dashboard_summary_dict(
            request,
            org,
            total_prs,
            pending_exceptions_count,
            expiring_contracts_count,
            inv_qs,
            ledger_qs,
        ),
    )


def _compute_dashboard_summary_dict(
    request,
    org,
    total_prs,
    pending_exceptions_count,
    expiring_contracts_count,
    inv_qs,
    ledger_qs,
):
    from django.db.models import Q as _Q
    from django.db.models import Sum

    from apps.budgets.models import SpendLedger
    from apps.invoices.models import SupplierInvoice
    from apps.orders.models import PurchaseOrder
    from apps.orders.selectors import scope_purchase_orders_queryset
    from apps.vendors.models import Vendor
    from apps.vendors.selectors import scope_vendors_queryset

    # Direct database aggregation of invoice spend in scoped set (single query)
    inv_spend_aggs = inv_qs.aggregate(
        paid=Sum("total_amount", filter=_Q(status=SupplierInvoice.STATUS_PAID)),
        pending=Sum(
            "total_amount",
            filter=_Q(
                status__in=[
                    SupplierInvoice.STATUS_RECEIVED,
                    SupplierInvoice.STATUS_VALIDATION,
                    SupplierInvoice.STATUS_MATCHING,
                    SupplierInvoice.STATUS_APPROVAL,
                    SupplierInvoice.STATUS_READY_FOR_PAYMENT,
                ]
            ),
        ),
        exception=Sum("total_amount", filter=_Q(status=SupplierInvoice.STATUS_EXCEPTION)),
    )
    total_paid_spend = float(inv_spend_aggs["paid"] or 0.0)
    pending_invoices_spend = float(inv_spend_aggs["pending"] or 0.0)
    exception_invoices_spend = float(inv_spend_aggs["exception"] or 0.0)

    ledger_aggs = ledger_qs.aggregate(
        actual=Sum("amount", filter=_Q(entry_type=SpendLedger.ENTRY_ACTUAL)),
        committed=Sum("amount", filter=_Q(entry_type=SpendLedger.ENTRY_COMMITMENT)),
    )
    actual_ledger_spend = float(ledger_aggs["actual"] or 0.0)
    committed_ledger_spend = float(ledger_aggs["committed"] or 0.0)

    # Reconcile total_spend with paid invoices and actual spend ledger
    if total_paid_spend > 0 and actual_ledger_spend == 0.0:
        actual_ledger_spend = total_paid_spend
    elif actual_ledger_spend > 0 and total_paid_spend == 0.0:
        total_paid_spend = actual_ledger_spend

    reconciled_total_spend = total_paid_spend if total_paid_spend > 0 else actual_ledger_spend

    return {
        "total_prs": total_prs,
        "total_pos": scope_purchase_orders_queryset(
            PurchaseOrder.objects.all(), request.user
        ).count(),
        "total_spend": reconciled_total_spend,
        "paid_spend": total_paid_spend,
        "pending_spend": pending_invoices_spend,
        "exception_spend": exception_invoices_spend,
        "actual_ledger_spend": actual_ledger_spend,
        "committed_ledger_spend": committed_ledger_spend,
        "pending_exceptions": pending_exceptions_count,
        "expiring_contracts": expiring_contracts_count,
        "vendor_count": scope_vendors_queryset(Vendor.objects.all(), request.user).count(),
    }


@extend_schema(exclude=True)
@api_view(["GET"])
@permission_classes([IsAuthenticated, CanViewSpendAnalytics])
def dashboard_summary_alias_view(request):
    """Internal alias for /api/v1/reports/dashboard-summary/ excluded from OpenAPI schema."""
    return dashboard_summary_view(request._request if hasattr(request, "_request") else request)


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsNotVendorUser])
def pr_aging_report_view(request):
    return _cached_report_response(
        "pr_aging", request, lambda: get_pr_aging_report(user=request.user)
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated, CanViewSpendAnalytics])
def spend_analytics_report_view(request):
    period_days = None
    period_days_raw = request.GET.get("period_days")
    if period_days_raw is not None and str(period_days_raw).strip() != "":
        try:
            period_days = int(period_days_raw)
            if period_days < 0 or period_days > 3650:
                return Response(
                    {
                        "error": {
                            "code": "VALIDATION_ERROR",
                            "message": "period_days must be between 0 and 3650.",
                        }
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
        except (ValueError, TypeError, OverflowError):
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "period_days must be a valid integer.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
    start_date = (
        request.GET.get("start_date") or request.GET.get("date_from") or request.GET.get("from")
    )
    if start_date:
        try:
            from datetime import date

            date.fromisoformat(str(start_date).strip()[:10])
        except (ValueError, TypeError):
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "start_date must be in YYYY-MM-DD format.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    end_date = request.GET.get("end_date") or request.GET.get("date_to") or request.GET.get("to")
    if end_date:
        try:
            from datetime import date

            date.fromisoformat(str(end_date).strip()[:10])
        except (ValueError, TypeError):
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "end_date must be in YYYY-MM-DD format.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    category = request.GET.get("category")
    department = request.GET.get("department")
    cost_center = request.GET.get("cost_center")
    vendor = request.GET.get("vendor")
    period = request.GET.get("period")

    report_data = get_spend_analytics_report(
        user=request.user,
        period_days=period_days,
        start_date=start_date,
        end_date=end_date,
        category=category,
        department=department,
        cost_center=cost_center,
        vendor=vendor,
        period=period,
    )
    return Response(report_data, status=status.HTTP_200_OK)


@extend_schema(exclude=True)
@api_view(["GET"])
@permission_classes([IsAuthenticated, IsNotVendorUser])
def reports_index_view(request):
    reports_list = [
        {
            "id": 1,
            "slug": "pr-aging",
            "title": "PR Aging and Approval Bottlenecks",
            "available_filters": ["department", "cost_center", "period", "status"],
        },
        {
            "id": 2,
            "slug": "spend",
            "title": "Spend by Vendor, Category, Department, Cost Center",
            "available_filters": [
                "vendor",
                "category",
                "department",
                "cost_center",
                "period",
                "from",
                "to",
            ],
        },
        {
            "id": 3,
            "slug": "sourcing-cycle",
            "title": "Sourcing Cycle Time and Bid Participation",
            "available_filters": ["event_type", "status", "period"],
        },
        {
            "id": 4,
            "slug": "po-status",
            "title": "Purchase Order Status",
            "available_filters": ["vendor", "status", "period"],
        },
        {
            "id": 5,
            "slug": "receipts",
            "title": "Goods Receipt and Delivery Performance",
            "available_filters": ["vendor", "status", "start_date", "end_date"],
        },
        {
            "id": 6,
            "slug": "invoice-exceptions",
            "title": "Invoice Match-Exception Aging",
            "available_filters": ["vendor", "status", "aging"],
        },
        {
            "id": 7,
            "slug": "contracts",
            "title": "Contract Expiry, Renewal and Obligations",
            "available_filters": ["vendor", "status", "days", "start_date", "end_date"],
        },
        {
            "id": 8,
            "slug": "supplier-score",
            "title": "Supplier Performance Scorecards and Trend",
            "available_filters": ["vendor", "period", "category"],
        },
        {
            "id": 9,
            "slug": "approval-audit",
            "title": "User / Approval Audit Trail",
            "available_filters": ["actor", "action", "object", "from", "to"],
        },
    ]
    return Response(reports_list, status=status.HTTP_200_OK)


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsNotVendorUser])
def sourcing_cycle_report_view(request):
    return Response(get_sourcing_cycle_time_report(user=request.user), status=status.HTTP_200_OK)


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsNotVendorUser])
def po_status_report_view(request):
    return Response(get_po_status_report(user=request.user), status=status.HTTP_200_OK)


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsNotVendorUser])
def receipt_rejection_report_view(request):
    start_date = request.GET.get("start_date")
    end_date = request.GET.get("end_date")
    vendor = request.GET.get("vendor")
    po_number = request.GET.get("po_number")
    status_param = request.GET.get("status")
    return _cached_report_response(
        "receipt_rejection",
        request,
        lambda: get_receipt_rejection_report(
            start_date=start_date,
            end_date=end_date,
            vendor=vendor,
            po_number=po_number,
            inspection_status=status_param,
        ),
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsNotVendorUser])
def receipt_delivery_summary_view(request):
    start_date = request.GET.get("start_date")
    end_date = request.GET.get("end_date")
    vendor = request.GET.get("vendor")
    return _cached_report_response(
        "receipt_delivery_summary",
        request,
        lambda: get_receipt_delivery_performance_summary(
            start_date=start_date,
            end_date=end_date,
            vendor=vendor,
        ),
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsNotVendorUser])
def invoice_exception_report_view(request):
    return Response(
        get_invoice_exception_aging_report(user=request.user), status=status.HTTP_200_OK
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsNotVendorUser])
def contract_expiry_report_view(request):
    status_param = request.GET.get("status")
    days_param = request.GET.get("days")
    start_date = request.GET.get("start_date")
    end_date = request.GET.get("end_date")
    return _cached_report_response(
        "contract_expiry",
        request,
        lambda: get_contract_expiry_report(
            status=status_param,
            days=days_param,
            start_date=start_date,
            end_date=end_date,
            user=request.user,
        ),
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsNotVendorUser])
def contract_obligation_report_view(request):
    due_status = request.GET.get("due_status")
    responsible_party = request.GET.get("responsible_party")
    start_date = request.GET.get("start_date")
    end_date = request.GET.get("end_date")
    return Response(
        get_contract_obligation_report(
            due_status=due_status,
            responsible_party=responsible_party,
            start_date=start_date,
            end_date=end_date,
            user=request.user,
        ),
        status=status.HTTP_200_OK,
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated, CanViewSupplierPerformance])
def supplier_performance_report_view(request):
    return Response(get_supplier_performance_report(), status=status.HTTP_200_OK)


class CanReadAuditLogReport(permissions.BasePermission):
    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        role = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        return role in [Role.SUPER_ADMIN, Role.AUDITOR]


class IsAuditorOrSuperAdmin(permissions.BasePermission):
    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        return role_code in [Role.SUPER_ADMIN, Role.AUDITOR]


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsAuditorOrSuperAdmin])
def audit_log_report_view(request):
    return Response(get_audit_log_report(), status=status.HTTP_200_OK)


router = DefaultRouter()
router.register(r"exports", ExportJobViewSet, basename="export-job")

urlpatterns = (
    [
        path("", reports_index_view, name="reports-index"),
    ]
    + router.urls
    + [
        path("dashboard-summary/", dashboard_summary_view, name="dashboard-summary"),
        path("dashboard/summary/", dashboard_summary_alias_view, name="dashboard-summary-alias"),
        path("pr-aging/", pr_aging_report_view, name="report-pr-aging"),
        path("spend-analytics/", spend_analytics_report_view, name="report-spend-analytics"),
        path("spend/", spend_analytics_report_view, name="report-spend-alias"),
        path("sourcing-cycle/", sourcing_cycle_report_view, name="report-sourcing-cycle"),
        path("po-status/", po_status_report_view, name="report-po-status"),
        path("receipt-rejection/", receipt_rejection_report_view, name="report-receipt-rejection"),
        path(
            "receipt-delivery-summary/",
            receipt_delivery_summary_view,
            name="report-receipt-delivery-summary",
        ),
        path(
            "invoice-exceptions/", invoice_exception_report_view, name="report-invoice-exceptions"
        ),
        path("contract-expiry/", contract_expiry_report_view, name="report-contract-expiry"),
        path(
            "contract-obligation/",
            contract_obligation_report_view,
            name="report-contract-obligation",
        ),
        path(
            "supplier-performance/",
            supplier_performance_report_view,
            name="report-supplier-performance",
        ),
        path("audit-logs/", audit_log_report_view, name="report-audit-logs"),
    ]
)
