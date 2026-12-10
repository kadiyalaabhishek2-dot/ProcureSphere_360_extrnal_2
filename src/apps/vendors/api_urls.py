from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Count, Prefetch, Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.urls import path
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter
from rest_framework.views import APIView

from apps.core.pagination import StandardResultsSetPagination
from apps.core.validators import validate_no_html_or_script
from apps.orders.models import PurchaseOrder
from apps.scorecards.models import (
    PERFORMANCE_GOOD_THRESHOLD,
    PERFORMANCE_ISSUE_THRESHOLD,
    VendorScorecard,
)
from apps.vendors.filters import VendorFilter, annotate_governance
from apps.vendors.models import (
    Vendor,
    VendorCategory,
    VendorContact,
    VendorDocument,
    VendorRiskRecord,
)
from apps.vendors.permissions import (
    GovernanceOperatePermission,
    VendorAccessPermission,
    VendorRiskRecordAccessPermission,
)
from apps.vendors.selectors import get_vendor_change_history, scope_vendors_queryset
from apps.vendors.services import (
    allowed_governance_transitions,
    approve_vendor_service,
    delete_vendor_service,
    record_vendor_risk_assessment_service,
    set_vendor_status_governance_service,
)


class VendorCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = VendorCategory
        fields = ["id", "name", "code", "description"]


def _clean_safe_api_text(value, field_label):
    try:
        return validate_no_html_or_script(value, field_label)
    except DjangoValidationError as exc:
        raise serializers.ValidationError(exc.messages[0])


class VendorContactSerializer(serializers.ModelSerializer):
    def validate_first_name(self, value):
        return _clean_safe_api_text(value, "First name")

    def validate_last_name(self, value):
        return _clean_safe_api_text(value, "Last name")

    def validate_designation(self, value):
        return _clean_safe_api_text(value, "Designation")

    class Meta:
        model = VendorContact
        fields = [
            "id",
            "first_name",
            "last_name",
            "email",
            "phone",
            "designation",
            "is_primary",
            "created_at",
        ]


class VendorDocumentSerializer(serializers.ModelSerializer):
    document_type_display = serializers.CharField(
        source="get_document_type_display", read_only=True
    )
    verified_by_email = serializers.CharField(source="verified_by.email", read_only=True)
    is_expired = serializers.SerializerMethodField()
    is_expiring_soon = serializers.SerializerMethodField()

    class Meta:
        model = VendorDocument
        fields = [
            "id",
            "vendor",
            "document_type",
            "document_type_display",
            "title",
            "expiry_date",
            "is_verified",
            "verified_by",
            "verified_by_email",
            "is_expired",
            "is_expiring_soon",
            "created_at",
            "updated_at",
        ]

    def get_is_expired(self, obj):
        if not obj.expiry_date:
            return False
        return obj.expiry_date < date.today()

    def get_is_expiring_soon(self, obj):
        if not obj.expiry_date:
            return False
        today = date.today()
        return today <= obj.expiry_date <= (today + timedelta(days=30))


class VendorRiskRecordSerializer(serializers.ModelSerializer):
    vendor_name = serializers.CharField(source="vendor.legal_name", read_only=True)
    vendor_number = serializers.CharField(source="vendor.vendor_number", read_only=True)
    assessed_by_email = serializers.CharField(source="assessed_by.email", read_only=True)

    class Meta:
        model = VendorRiskRecord
        fields = [
            "id",
            "vendor",
            "vendor_name",
            "vendor_number",
            "risk_level",
            "risk_flags",
            "assessment_notes",
            "assessed_by",
            "assessed_by_email",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "assessed_by", "assessed_by_email", "created_at", "updated_at"]


class VendorSerializer(serializers.ModelSerializer):
    def validate_legal_name(self, value):
        val = (value or "").strip()
        if not val:
            raise serializers.ValidationError("This field may not be blank.")
        if len(val) > 255:
            raise serializers.ValidationError("Ensure this field has no more than 255 characters.")
        return _clean_safe_api_text(val, "Legal name")

    def validate_trade_name(self, value):
        return _clean_safe_api_text(value, "Trade name")

    def validate_registration_number(self, value):
        return _clean_safe_api_text(value, "Registration number")

    def validate_address(self, value):
        return _clean_safe_api_text(value, "Address")

    def validate_bank_name(self, value):
        return _clean_safe_api_text(value, "Bank name")

    def validate_phone(self, value):
        if not value:
            return value
        import re

        val = str(value).strip()
        if re.search(r"[a-zA-Z]", val) or not re.match(r"^[\d\+\-\(\)\s]{7,25}$", val):
            raise serializers.ValidationError(
                "Enter a valid phone number (digits and standard phone symbols only)."
            )
        return val

    def validate_tax_identification_number(self, value):
        if not value:
            return value
        val = value.strip()
        qs = Vendor.objects.filter(tax_identification_number__iexact=val)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(
                "A vendor with this tax identification number already exists (case-insensitive)."
            )
        return val

    def validate(self, attrs):
        pan = (
            (attrs.get("pan_number", getattr(self.instance, "pan_number", "")) or "")
            .strip()
            .upper()
        )
        gstin = (attrs.get("gstin", getattr(self.instance, "gstin", "")) or "").strip().upper()
        if pan and gstin:
            if len(gstin) >= 12 and gstin[2:12] != pan:
                raise serializers.ValidationError(
                    {
                        "gstin": f"GSTIN '{gstin}' does not match PAN '{pan}' (characters 3-12 must match PAN)."
                    }
                )
        return attrs

    category_name = serializers.CharField(source="category.name", read_only=True)
    category_code = serializers.CharField(source="category.code", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    vendor_code = serializers.CharField(source="vendor_number", read_only=True)

    documents = VendorDocumentSerializer(many=True, read_only=True)
    contacts = VendorContactSerializer(many=True, read_only=True)
    risk_records = VendorRiskRecordSerializer(many=True, read_only=True)

    current_risk_level = serializers.SerializerMethodField()
    risk_assessment_notes = serializers.SerializerMethodField()
    last_risk_assessment_date = serializers.SerializerMethodField()
    last_assessed_by_email = serializers.SerializerMethodField()

    performance_band = serializers.SerializerMethodField()
    latest_performance_score = serializers.SerializerMethodField()
    latest_performance_period = serializers.SerializerMethodField()

    def _cached_latest_scorecard(self, obj):
        cache = self._latest_scorecard_cache
        if obj.pk not in cache:
            if (
                hasattr(obj, "_prefetched_objects_cache")
                and "scorecards" in obj._prefetched_objects_cache
            ):
                scorecards = obj._prefetched_objects_cache["scorecards"]
                sorted_cards = sorted(scorecards, key=lambda c: c.created_at, reverse=True)
                cache[obj.pk] = sorted_cards[0] if sorted_cards else None
            else:
                cache[obj.pk] = (
                    obj.scorecards.only("composite_score", "evaluation_period")
                    .order_by("-created_at")
                    .first()
                )
        return cache[obj.pk]

    def get_performance_band(self, obj):
        card = self._cached_latest_scorecard(obj)
        if card is None or card.composite_score is None:
            return "NO_DATA"
        if card.composite_score >= PERFORMANCE_GOOD_THRESHOLD:
            return "GOOD"
        if card.composite_score >= PERFORMANCE_ISSUE_THRESHOLD:
            return "WATCH"
        return "ISSUE"

    def get_latest_performance_score(self, obj):
        card = self._cached_latest_scorecard(obj)
        return float(card.composite_score) if card and card.composite_score is not None else None

    def get_latest_performance_period(self, obj):
        card = self._cached_latest_scorecard(obj)
        return card.evaluation_period if card else None

    active_pos_count = serializers.SerializerMethodField()
    active_pos_total_amount = serializers.SerializerMethodField()
    total_pos_count = serializers.SerializerMethodField()
    total_po_spend = serializers.SerializerMethodField()
    documents_summary = serializers.SerializerMethodField()
    contacts_count = serializers.SerializerMethodField()

    class Meta:
        model = Vendor
        fields = [
            "id",
            "legal_name",
            "trade_name",
            "vendor_number",
            "vendor_code",
            "tax_identification_number",
            "pan_number",
            "gstin",
            "registration_number",
            "category",
            "category_name",
            "category_code",
            "status",
            "status_display",
            "status_notes",
            "email",
            "phone",
            "address",
            "bank_name",
            "bank_account_number",
            "bank_routing_code",
            "current_risk_level",
            "risk_assessment_notes",
            "last_risk_assessment_date",
            "last_assessed_by_email",
            "performance_band",
            "latest_performance_score",
            "latest_performance_period",
            "active_pos_count",
            "active_pos_total_amount",
            "total_pos_count",
            "total_po_spend",
            "documents_summary",
            "contacts_count",
            "documents",
            "contacts",
            "risk_records",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["status", "vendor_number", "vendor_code"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._latest_scorecard_cache = {}

    def _get_latest_risk(self, obj):
        if (
            hasattr(obj, "_prefetched_objects_cache")
            and "risk_records" in obj._prefetched_objects_cache
        ):
            records = obj._prefetched_objects_cache["risk_records"]
            if records:
                sorted_recs = sorted(records, key=lambda r: r.created_at, reverse=True)
                return sorted_recs[0]
            return None
        records = getattr(obj, "_prefetched_risk_records", None)
        if records is not None:
            return records[0] if records else None
        return obj.risk_records.order_by("-created_at").first()

    def get_current_risk_level(self, obj):
        latest = self._get_latest_risk(obj)
        return latest.risk_level if latest else VendorRiskRecord.RISK_LEVEL_LOW

    def get_risk_assessment_notes(self, obj):
        latest = self._get_latest_risk(obj)
        return latest.assessment_notes if latest else ""

    def get_last_risk_assessment_date(self, obj):
        latest = self._get_latest_risk(obj)
        return latest.created_at.isoformat() if latest else None

    def get_last_assessed_by_email(self, obj):
        latest = self._get_latest_risk(obj)
        return latest.assessed_by.email if latest and latest.assessed_by else None

    def _get_all_pos(self, obj):
        if (
            hasattr(obj, "_prefetched_objects_cache")
            and "purchase_orders" in obj._prefetched_objects_cache
        ):
            return obj._prefetched_objects_cache["purchase_orders"]
        return list(obj.purchase_orders.all())

    def get_active_pos_count(self, obj):
        pos = self._get_all_pos(obj)
        active_statuses = {
            PurchaseOrder.STATUS_ISSUED,
            PurchaseOrder.STATUS_ACKNOWLEDGED,
            PurchaseOrder.STATUS_PARTIAL_RECEIPT,
        }
        return sum(1 for po in pos if po.status in active_statuses)

    def get_active_pos_total_amount(self, obj):
        pos = self._get_all_pos(obj)
        active_statuses = {
            PurchaseOrder.STATUS_ISSUED,
            PurchaseOrder.STATUS_ACKNOWLEDGED,
            PurchaseOrder.STATUS_PARTIAL_RECEIPT,
        }
        total = sum(
            (po.total_amount for po in pos if po.status in active_statuses), Decimal("0.00")
        )
        return float(total)

    def get_total_pos_count(self, obj):
        pos = self._get_all_pos(obj)
        return len(pos)

    def get_total_po_spend(self, obj):
        pos = self._get_all_pos(obj)
        total = sum(
            (po.total_amount for po in pos if po.status != PurchaseOrder.STATUS_CANCELLED),
            Decimal("0.00"),
        )
        return float(total)

    def get_contacts_count(self, obj):
        if (
            hasattr(obj, "_prefetched_objects_cache")
            and "contacts" in obj._prefetched_objects_cache
        ):
            return len(obj._prefetched_objects_cache["contacts"])
        return obj.contacts.count()

    def get_documents_summary(self, obj):
        if (
            hasattr(obj, "_prefetched_objects_cache")
            and "documents" in obj._prefetched_objects_cache
        ):
            docs = obj._prefetched_objects_cache["documents"]
        else:
            docs = list(obj.documents.all())
        today = date.today()
        thirty_days = today + timedelta(days=30)

        total_docs = len(docs)
        verified_docs = sum(1 for d in docs if d.is_verified)
        expired_docs = sum(1 for d in docs if d.expiry_date and d.expiry_date < today)
        expiring_soon_docs = sum(
            1 for d in docs if d.expiry_date and today <= d.expiry_date <= thirty_days
        )

        doc_types = {d.document_type for d in docs}
        required_types = {
            VendorDocument.DOC_TYPE_CERT,
            VendorDocument.DOC_TYPE_TAX,
            VendorDocument.DOC_TYPE_BANK,
        }
        missing_required = list(required_types - doc_types)

        return {
            "total_documents": total_docs,
            "verified_documents": verified_docs,
            "expired_documents": expired_docs,
            "expiring_soon_documents": expiring_soon_docs,
            "missing_required_docs": missing_required,
            "is_fully_compliant": (
                total_docs >= 3
                and verified_docs >= 3
                and expired_docs == 0
                and len(missing_required) == 0
            ),
        }

    def create(self, validated_data):
        import random
        import time

        from django.db import IntegrityError, transaction

        from apps.core.services import generate_document_number

        for attempt in range(15):
            try:
                with transaction.atomic():
                    validated_data["vendor_number"] = generate_document_number(
                        Vendor, "vendor_number", "VND", offset=attempt
                    )
                    return super().create(validated_data)
            except IntegrityError:
                if attempt < 14:
                    time.sleep(random.uniform(0.01, 0.05))
                    continue
                raise


class VendorRiskAndHistoryPermission(BasePermission):
    """Restricts vendor risk and history to procurement roles, auditor and super admin."""

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        role = getattr(user, "role_code", None) or (
            user.role.code if getattr(user, "role", None) else None
        )
        from apps.accounts.models import Role

        if request.method in SAFE_METHODS:
            return role in {
                Role.SUPER_ADMIN,
                Role.PROC_EXEC,
                Role.PROC_MGR,
                Role.AUDITOR,
                Role.FINANCE_AP,
                Role.LEGAL_MGR,
            }
        return role in {Role.SUPER_ADMIN, Role.PROC_MGR, Role.PROC_EXEC}


class VendorViewSet(viewsets.ModelViewSet):
    pagination_class = StandardResultsSetPagination
    queryset = (
        Vendor.objects.select_related("category")
        .prefetch_related(
            "documents",
            "documents__verified_by",
            "contacts",
            "risk_records",
            "risk_records__assessed_by",
            "purchase_orders",
            "scorecards",
        )
        .order_by("legal_name", "id")
    )
    serializer_class = VendorSerializer
    permission_classes = [IsAuthenticated, VendorAccessPermission]
    search_fields = [
        "legal_name",
        "trade_name",
        "vendor_number",
        "tax_identification_number",
        "pan_number",
        "gstin",
        "email",
    ]
    ordering_fields = ["created_at", "legal_name", "vendor_number", "status"]

    def get_permissions(self):
        if hasattr(self, "action") and self.action:
            action_func = getattr(self, self.action, None)
            if action_func:
                perms = None
                if hasattr(action_func, "kwargs"):
                    perms = action_func.kwargs.get("permission_classes")
                if perms is None and hasattr(action_func, "permission_classes"):
                    perms = action_func.permission_classes
                if perms is not None:
                    return [p() for p in perms]
        return super().get_permissions()

    def get_queryset(self):
        user = self.request.user
        base_qs = Vendor.objects.select_related("category").prefetch_related(
            "documents",
            "documents__verified_by",
            "contacts",
            Prefetch(
                "risk_records",
                queryset=VendorRiskRecord.objects.select_related("assessed_by").order_by(
                    "-created_at"
                ),
            ),
            Prefetch(
                "scorecards",
                queryset=VendorScorecard.objects.only(
                    "id",
                    "vendor_id",
                    "composite_score",
                    "evaluation_period",
                    "created_at",
                ).order_by("-created_at"),
            ),
            Prefetch(
                "purchase_orders",
                queryset=PurchaseOrder.objects.only("id", "vendor_id", "status", "total_amount"),
            ),
        )
        base_qs = scope_vendors_queryset(base_qs, user)
        qs = annotate_governance(base_qs)

        # Multi-tenant organization scoping:
        user_org = getattr(user, "effective_organization", None) or getattr(
            user, "organization", None
        )
        if getattr(user, "is_vendor", False) or getattr(user, "vendor_id", None):
            if getattr(user, "vendor_id", None):
                qs = qs.filter(id=user.vendor_id)
            elif getattr(user, "vendor", None):
                qs = qs.filter(id=user.vendor.id)
            else:
                return qs.none()
        elif not user.is_superuser:
            if user_org:
                is_hpe_org = (
                    user_org.code in ["ORG-HPE-01", "HPE-GLOBAL"]
                    or "Hewlett Packard" in user_org.name
                )
                v_org_filter = Q(organization=user_org) | (
                    Q(organization__isnull=True) & Q(created_by__organization=user_org)
                )
                if is_hpe_org:
                    v_org_filter |= Q(organization__isnull=True, created_by__isnull=True)
                qs = qs.filter(v_org_filter)

        filterset = VendorFilter(self.request.query_params, queryset=qs)
        if not filterset.is_valid():
            raise serializers.ValidationError(filterset.errors)
        qs = filterset.qs

        # Search query
        search_query = self.request.query_params.get("search", "").strip()
        if search_query:
            qs = qs.filter(
                Q(legal_name__icontains=search_query)
                | Q(trade_name__icontains=search_query)
                | Q(vendor_number__icontains=search_query)
                | Q(tax_identification_number__icontains=search_query)
                | Q(pan_number__icontains=search_query)
                | Q(gstin__icontains=search_query)
                | Q(email__icontains=search_query)
            )

        # Compliance Status filter
        compliance_param = self.request.query_params.get("compliance_status", "").strip().lower()
        today = date.today()
        thirty_days = today + timedelta(days=30)
        if compliance_param == "expiring_soon":
            qs = qs.filter(
                documents__expiry_date__gte=today,
                documents__expiry_date__lte=thirty_days,
            ).distinct()
        elif compliance_param == "expired_docs":
            qs = qs.filter(documents__expiry_date__lt=today).distinct()
        elif compliance_param == "missing_docs":
            qs = qs.annotate(doc_count=Count("documents")).filter(doc_count__lt=3)

        # Sorting
        sort_by = (
            self.request.query_params.get("sort_by")
            or self.request.query_params.get("ordering")
            or ""
        ).strip()
        if sort_by:
            allowed_sorts = [
                "created_at",
                "-created_at",
                "legal_name",
                "-legal_name",
                "vendor_number",
                "-vendor_number",
                "status",
                "-status",
            ]
            if sort_by in allowed_sorts:
                tie_breaker = "-id" if sort_by.startswith("-") else "id"
                qs = qs.order_by(sort_by, tie_breaker)
        else:
            from django.db.models import Case, IntegerField, Value, When

            qs = qs.annotate(
                is_test_vendor=Case(
                    When(legal_name__istartswith="QA ", then=Value(1)),
                    When(legal_name__istartswith="Test ", then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
            ).order_by("is_test_vendor", "legal_name", "id")

        return qs

    def destroy(self, request, *args, **kwargs):
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
        from django.db.models import ProtectedError, RestrictedError

        vendor = self.get_object()
        try:
            delete_vendor_service(vendor=vendor, actor=request.user)
        except DjangoPermissionDenied as exc:
            return Response(
                {"error": {"code": "FORBIDDEN", "message": str(exc), "details": {}}},
                status=status.HTTP_403_FORBIDDEN,
            )
        except DjangoValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, "messages") and exc.messages else str(exc)
            return Response(
                {"error": {"code": "VALIDATION_ERROR", "message": msg, "details": {}}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except (ProtectedError, RestrictedError):
            return Response(
                {
                    "error": {
                        "code": "CONFLICT",
                        "message": "Vendor cannot be deleted because linked records still reference it.",
                        "details": {},
                    }
                },
                status=status.HTTP_409_CONFLICT,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)

    def perform_create(self, serializer):
        user = self.request.user if self.request.user.is_authenticated else None
        scoped_org = (
            getattr(user, "effective_organization", None)
            if user and not user.is_superuser
            else None
        )
        vendor = serializer.save(created_by=user, organization=scoped_org)
        from apps.audit.models import AuditLog

        AuditLog.objects.create(
            actor=self.request.user if self.request.user.is_authenticated else None,
            action=AuditLog.ACTION_CREATE,
            target_model="Vendor",
            target_object_id=str(vendor.id),
            previous_state={},
            new_state={
                "vendor_number": vendor.vendor_number,
                "legal_name": vendor.legal_name,
                "status": vendor.status,
            },
            ip_address=self.request.META.get("REMOTE_ADDR", ""),
        )

    @action(
        detail=True,
        methods=["get", "post"],
        url_path="risk",
        permission_classes=[IsAuthenticated, VendorRiskAndHistoryPermission],
    )
    def risk(self, request, pk=None):
        vendor = self.get_object()
        if request.method == "GET":
            records = vendor.risk_records.select_related("assessed_by").order_by("-created_at")
            return Response(
                VendorRiskRecordSerializer(records, many=True).data, status=status.HTTP_200_OK
            )

        risk_level = str(request.data.get("risk_level", "")).upper()
        risk_flags = request.data.get("risk_flags", [])
        notes = str(request.data.get("notes", request.data.get("assessment_notes", ""))).strip()
        if not notes:
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "Assessment notes are mandatory.",
                        "details": {"notes": ["This field is required."]},
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            record = record_vendor_risk_assessment_service(
                vendor=vendor,
                assessor=request.user,
                risk_level=risk_level,
                risk_flags=risk_flags,
                notes=notes,
            )
            return Response(VendorRiskRecordSerializer(record).data, status=status.HTTP_201_CREATED)
        except (DjangoValidationError, DRFValidationError) as exc:
            msg = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": msg[0] if isinstance(msg, list) else str(exc),
                        "details": (
                            {"notes": msg} if "notes" in str(msg).lower() else {"risk_level": msg}
                        ),
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(
        detail=True,
        methods=["post"],
        url_path="set-status",
        permission_classes=[IsAuthenticated, GovernanceOperatePermission],
    )
    def set_status(self, request, pk=None):
        vendor = self.get_object()
        new_status = str(request.data.get("status", "")).upper()
        notes = str(request.data.get("notes", request.data.get("reason", ""))).strip()
        try:
            vendor = set_vendor_status_governance_service(
                vendor=vendor,
                actor=request.user,
                new_status=new_status,
                notes=notes,
            )
        except DjangoValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, "messages") and exc.messages else str(exc)
            return Response(
                {"error": {"code": "INVALID", "message": msg, "details": {}}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(self.get_serializer(vendor).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path="allowed-transitions")
    def allowed_transitions(self, request, pk=None):
        vendor = self.get_object()
        allowed = allowed_governance_transitions(vendor, request.user)
        return Response({"allowed": allowed}, status=status.HTTP_200_OK)

    @action(
        detail=True,
        methods=["get"],
        url_path="history",
        permission_classes=[IsAuthenticated, VendorRiskAndHistoryPermission],
    )
    def history(self, request, pk=None):
        vendor = self.get_object()
        entries = get_vendor_change_history(vendor)
        data = [
            {
                "id": str(entry.id),
                "action": entry.action,
                "object": entry.target_model,
                "target_object_id": entry.target_object_id,
                "actor_email": entry.actor.email if entry.actor else None,
                "timestamp": entry.timestamp.isoformat(),
                "previous_state": entry.previous_state,
                "new_state": entry.new_state,
            }
            for entry in entries
        ]
        return Response(data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path="documents")
    def documents(self, request, pk=None):
        vendor = self.get_object()
        docs = vendor.documents.all().order_by("-created_at")
        return Response(VendorDocumentSerializer(docs, many=True).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path=r"documents/(?P<doc_id>[^/.]+)/download")
    def download_document(self, request, pk=None, doc_id=None):
        vendor = self.get_object()
        doc = get_object_or_404(VendorDocument, id=doc_id, vendor=vendor)
        if not doc.file:
            return Response({"detail": "File not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            file_handle = doc.file.open("rb")
        except (FileNotFoundError, OSError):
            return Response(
                {"detail": "Document file not found on storage."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return FileResponse(
            file_handle, as_attachment=True, filename=doc.title or "document"
        )

    @action(detail=False, methods=["get"], url_path="summary")
    def summary(self, request):
        """
        GET /api/v1/vendors/summary/
        Returns comprehensive KPI metrics for the Vendor Risk & Governance Desk.
        """
        qs = self.get_queryset()

        total_vendors = qs.count()
        status_counts = dict(qs.order_by().values_list("status").annotate(count=Count("id")))
        active_vendors = status_counts.get(Vendor.STATUS_ACTIVE, 0)
        on_hold_vendors = status_counts.get(Vendor.STATUS_ON_HOLD, 0)
        suspended_vendors = status_counts.get(Vendor.STATUS_SUSPENDED, 0)
        kyc_review_vendors = status_counts.get(Vendor.STATUS_KYC_REVIEW, 0) + status_counts.get(
            Vendor.STATUS_SUBMITTED, 0
        )
        draft_vendors = status_counts.get(Vendor.STATUS_DRAFT, 0)
        rejected_vendors = status_counts.get(Vendor.STATUS_REJECTED, 0)

        high_risk_count = (
            qs.filter(risk_records__risk_level=VendorRiskRecord.RISK_LEVEL_HIGH).distinct().count()
        )
        medium_risk_count = (
            qs.filter(risk_records__risk_level=VendorRiskRecord.RISK_LEVEL_MEDIUM)
            .exclude(risk_records__risk_level=VendorRiskRecord.RISK_LEVEL_HIGH)
            .distinct()
            .count()
        )
        low_risk_count = max(0, total_vendors - high_risk_count - medium_risk_count)

        today = date.today()
        thirty_days = today + timedelta(days=30)
        expiring_docs_count = (
            qs.filter(
                Q(documents__expiry_date__lt=today)
                | Q(documents__expiry_date__gte=today, documents__expiry_date__lte=thirty_days)
            )
            .distinct()
            .count()
        )
        missing_docs_count = (
            qs.annotate(doc_count=Count("documents")).filter(doc_count__lt=3).count()
        )

        return Response(
            {
                "total_vendors": total_vendors,
                "monitored_operational_vendors": active_vendors
                + on_hold_vendors
                + suspended_vendors,
                "active_vendors": active_vendors,
                "on_hold_vendors": on_hold_vendors,
                "suspended_vendors": suspended_vendors,
                "draft_vendors": draft_vendors,
                "rejected_vendors": rejected_vendors,
                "high_risk_vendors": high_risk_count,
                "medium_risk_vendors": medium_risk_count,
                "low_risk_vendors": low_risk_count,
                "kyc_reviews_count": kyc_review_vendors,
                "expiring_docs_vendors": expiring_docs_count,
                "missing_docs_vendors": missing_docs_count,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["get"], url_path="dossier")
    def dossier(self, request, pk=None):
        """
        GET /api/v1/vendors/<uuid:pk>/dossier/
        Returns complete supplier compliance dossier for governance audits.
        """
        vendor = self.get_object()
        serializer = self.get_serializer(vendor)

        pos = vendor.purchase_orders.select_related("cost_center").order_by("-created_at")[:10]
        recent_pos_data = [
            {
                "id": str(po.id),
                "po_number": po.po_number,
                "version": po.version,
                "status": po.status,
                "status_display": po.get_status_display(),
                "total_amount": float(po.total_amount),
                "cost_center_code": po.cost_center.code if po.cost_center else None,
                "created_at": po.created_at.isoformat(),
            }
            for po in pos
        ]

        from .selectors import get_vendor_open_transactions
        from .services import allowed_governance_transitions

        exposure_data = get_vendor_open_transactions(vendor)
        data = serializer.data
        data["recent_purchase_orders"] = recent_pos_data
        data["exposure"] = exposure_data["summary"]
        data["allowed_transitions"] = allowed_governance_transitions(vendor, request.user)
        return Response(data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path="exposure")
    def exposure(self, request, pk=None):
        """
        GET /api/v1/vendors/<uuid:pk>/exposure/
        Returns open transaction counts and allowed transitions for governance status changes.
        """
        vendor = self.get_object()
        from .selectors import get_vendor_open_transactions
        from .services import allowed_governance_transitions

        exposure_data = get_vendor_open_transactions(vendor)
        return Response(
            {
                "vendor_id": str(vendor.id),
                "legal_name": vendor.legal_name,
                "vendor_number": vendor.vendor_number,
                "status": vendor.status,
                "status_display": vendor.get_status_display(),
                "status_notes": vendor.status_notes,
                "exposure": exposure_data["summary"],
                "allowed_transitions": allowed_governance_transitions(vendor, request.user),
            },
            status=status.HTTP_200_OK,
        )


class VendorCategoryViewSet(viewsets.ModelViewSet):
    queryset = VendorCategory.objects.order_by("name")
    serializer_class = VendorCategorySerializer
    permission_classes = [IsAuthenticated, VendorAccessPermission]
    http_method_names = ["get", "post", "put", "patch", "head", "options"]
    search_fields = ["name", "code", "description"]

    def get_queryset(self):
        qs = super().get_queryset()
        search_param = (
            self.request.query_params.get("search", "").strip()
            or self.request.query_params.get("q", "").strip()
        )
        if search_param:
            from django.db.models import Q

            terms = search_param.split()
            for term in terms:
                qs = qs.filter(
                    Q(name__icontains=term)
                    | Q(code__icontains=term)
                    | Q(description__icontains=term)
                )
        return qs


class VendorRiskRecordViewSet(viewsets.ModelViewSet):
    queryset = VendorRiskRecord.objects.select_related("vendor", "assessed_by").order_by(
        "-created_at"
    )
    serializer_class = VendorRiskRecordSerializer
    permission_classes = [IsAuthenticated, VendorRiskRecordAccessPermission]

    def perform_create(self, serializer):
        serializer.save(
            assessed_by=self.request.user if self.request.user.is_authenticated else None
        )

    def get_queryset(self):
        qs = self.queryset
        user = self.request.user
        if getattr(user, "is_vendor", False) or getattr(user, "vendor_id", None):
            if getattr(user, "vendor_id", None):
                qs = qs.filter(vendor_id=user.vendor_id)
            elif getattr(user, "vendor", None):
                qs = qs.filter(vendor=user.vendor)
            else:
                return qs.none()
        risk_level = self.request.query_params.get("risk_level")
        vendor_id = self.request.query_params.get("vendor_id")
        if risk_level:
            qs = qs.filter(risk_level=risk_level.upper())
        if vendor_id:
            qs = qs.filter(vendor_id=vendor_id)
        return qs


class VendorAssessRiskAPIView(APIView):
    """
    POST /api/v1/vendors/<uuid:pk>/assess-risk/
    Records a new VendorRiskRecord and optionally updates vendor status (ACTIVE, ON_HOLD, SUSPENDED).
    Allowed for Procurement Executives, Procurement Managers, and Super Admins (resolves DEF-014).
    Maintained for compatibility with Procurement Manager frontend (vendor_risk.html) and test suites.
    """

    permission_classes = [IsAuthenticated, GovernanceOperatePermission]

    def post(self, request, pk):
        vendor = get_object_or_404(Vendor, pk=pk)

        risk_level = str(request.data.get("risk_level", VendorRiskRecord.RISK_LEVEL_LOW)).upper()
        assessment_notes = str(
            request.data.get("notes", request.data.get("assessment_notes", ""))
        ).strip()
        risk_flags = request.data.get("risk_flags", [])
        governance_status = request.data.get("governance_status")

        valid_levels = [
            VendorRiskRecord.RISK_LEVEL_LOW,
            VendorRiskRecord.RISK_LEVEL_MEDIUM,
            VendorRiskRecord.RISK_LEVEL_HIGH,
            getattr(VendorRiskRecord, "RISK_LEVEL_CRITICAL", "CRITICAL"),
        ]
        if risk_level not in valid_levels:
            return Response(
                {"detail": f"Invalid risk level '{risk_level}'. Allowed: {valid_levels}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not assessment_notes:
            return Response(
                {
                    "detail": "Assessment notes / justification is required when recording vendor risk."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        risk_record = record_vendor_risk_assessment_service(
            vendor=vendor,
            assessor=request.user,
            risk_level=risk_level,
            risk_flags=risk_flags,
            notes=assessment_notes,
        )

        if governance_status:
            gov_status_upper = str(governance_status).upper()
            if gov_status_upper in [
                Vendor.STATUS_ACTIVE,
                Vendor.STATUS_ON_HOLD,
                Vendor.STATUS_SUSPENDED,
                Vendor.STATUS_REJECTED,
            ]:
                try:
                    if gov_status_upper == Vendor.STATUS_ACTIVE:
                        # Activation is only possible through the KYC-gated service.
                        approve_vendor_service(
                            vendor=vendor, manager=request.user, notes=assessment_notes
                        )
                    else:
                        set_vendor_status_governance_service(
                            vendor=vendor,
                            actor=request.user,
                            new_status=gov_status_upper,
                            notes=assessment_notes,
                        )
                    vendor.refresh_from_db()
                except DjangoValidationError as exc:
                    msg = exc.messages[0] if getattr(exc, "messages", None) else str(exc)
                    return Response(
                        {"detail": f"Governance status change failed: {msg}"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        return Response(
            {
                "message": f"Risk assessment recorded for {vendor.legal_name}: {risk_level} Risk.",
                "risk_record_id": str(risk_record.id),
                "vendor_id": str(vendor.id),
                "risk_level": risk_level,
                "vendor_status": vendor.status,
            },
            status=status.HTTP_200_OK,
        )


class VendorGovernanceStatusAPIView(APIView):
    """
    POST /api/v1/vendors/<uuid:pk>/governance-status/
    Manager governance action to set vendor status to ACTIVE, ON_HOLD, SUSPENDED, or REJECTED.
    Note: VendorViewSet.set_status (POST /api/v1/vendors/<uuid:pk>/set-status/) provides equivalent
    functionality on the ViewSet. This standalone route is maintained for compatibility
    with the Procurement Manager frontend (vendor_suspension.html) and existing test suites.
    """

    permission_classes = [IsAuthenticated, GovernanceOperatePermission]

    def post(self, request, pk):
        vendor = get_object_or_404(Vendor, pk=pk)

        new_status = str(request.data.get("status", "")).upper()
        notes = str(request.data.get("notes", request.data.get("reason", ""))).strip()

        if not notes:
            return Response(
                {"detail": "Governance notes are mandatory when modifying vendor status."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            if new_status == Vendor.STATUS_ACTIVE and vendor.status in [
                Vendor.STATUS_SUBMITTED,
                Vendor.STATUS_KYC_REVIEW,
                Vendor.STATUS_CHANGES_REQUIRED,
            ]:
                # Activation from initial KYC onboarding
                approve_vendor_service(vendor=vendor, manager=request.user, notes=notes)
                vendor.refresh_from_db()
            else:
                # Governance status change (hold, suspend, reinstate, reject)
                set_vendor_status_governance_service(
                    vendor=vendor, actor=request.user, new_status=new_status, notes=notes
                )
                vendor.refresh_from_db()

            if new_status == Vendor.STATUS_SUSPENDED:
                resp_message = "Vendor is suspended"
            else:
                resp_message = f"Vendor {vendor.legal_name} status updated to {new_status}."

            return Response(
                {
                    "message": resp_message,
                    "vendor_id": str(vendor.id),
                    "status": vendor.status,
                    "status_notes": vendor.status_notes,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            msg = e.messages[0] if hasattr(e, "messages") and e.messages else str(e)
            if msg.startswith("['") and msg.endswith("']"):
                msg = msg[2:-2]
            return Response(
                {
                    "error": {"code": "GOVERNANCE_ERROR", "message": msg, "details": {}},
                    "detail": msg,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )


router = DefaultRouter()
router.register(r"categories", VendorCategoryViewSet, basename="vendor-category")
router.register(r"risk-records", VendorRiskRecordViewSet, basename="vendor-risk-record")
router.register(r"", VendorViewSet, basename="vendor")

urlpatterns = [
    path(
        "<uuid:pk>/assess-risk/", VendorAssessRiskAPIView.as_view(), name="vendor-assess-risk-api"
    ),
    path(
        "<uuid:pk>/governance-status/",
        VendorGovernanceStatusAPIView.as_view(),
        name="vendor-governance-status-api",
    ),
] + router.urls
