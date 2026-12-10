from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from django.conf import settings
from django.test import RequestFactory, override_settings
from django.urls import reverse
from rest_framework import status

from apps.accounts.models import Role, User
from apps.approvals.models import ApprovalPolicy, ApprovalStep
from apps.approvals.services import evaluate_approval_chain
from apps.contracts.permissions import CanManageContract
from apps.core.context_processors import layout_context
from apps.core.exceptions import custom_exception_handler
from apps.organization.models import Department, Organization


@pytest.mark.django_db
class TestUnitDefectRemediation:
    def test_evaluate_approval_chain_zero_steps_is_pure_read_only(self):
        """
        DEF-002 / TC-APR-022:
        Evaluating an approval policy with zero steps must return [] and NOT
        execute database write mutations (no ApprovalStep.objects.get_or_create).
        """
        # Ensure other existing policies don't interfere with this isolated zero-step test
        ApprovalPolicy.objects.filter(is_active=True).update(is_active=False)

        org = Organization.objects.create(name="Zero Steps Org", code="ZS-ORG")
        dept = Department.objects.create(organization=org, name="Zero Steps Dept", code="ZSD")
        policy = ApprovalPolicy.objects.create(
            name="Zero Steps Test Policy",
            module=ApprovalPolicy.MODULE_PR,
            min_amount=Decimal("0.00"),
            max_amount=Decimal("10000.00"),
            department=dept,
            is_active=True,
        )
        assert policy.steps.count() == 0

        initial_step_count = ApprovalStep.objects.count()

        # Evaluate chain for this department's policy - must return empty list without creating rows in DB
        chain = evaluate_approval_chain(
            module=ApprovalPolicy.MODULE_PR,
            amount=Decimal("500.00"),
            department=dept,
        )
        assert chain == []
        assert ApprovalStep.objects.count() == initial_step_count

    def test_custom_exception_handler_sanitizes_500_in_production(self):
        """
        DEF-003:
        When settings.DEBUG is False, unhandled 500 exceptions must not expose
        internal raw exception strings (preventing CWE-209 information disclosure).
        """
        exc = RuntimeError(
            "Secret database credentials or internal stack trace: /var/procuresphere/secret.key"
        )
        context = {"request": MagicMock()}

        with override_settings(DEBUG=False):
            response = custom_exception_handler(exc, context)

            assert response is not None
            assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
            assert "error" in response.data
            assert response.data["error"]["code"] == "INTERNAL_SERVER_ERROR"
            assert (
                response.data["error"]["message"] == "An unexpected internal server error occurred."
            )
            # Details must be sanitized, not containing the sensitive string
            assert "secret.key" not in response.data["error"]["details"]
            assert (
                response.data["error"]["details"]
                == "An unexpected error occurred. Please contact the system administrator."
            )

    def test_custom_exception_handler_shows_details_in_debug_mode(self):
        """
        DEF-003:
        When settings.DEBUG is True, exception details should be exposed for developer debugging.
        """
        exc = RuntimeError("Debug mode explicit error message")
        context = {"request": MagicMock()}

        with override_settings(DEBUG=True):
            response = custom_exception_handler(exc, context)

            assert response is not None
            assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
            assert response.data["error"]["details"] == "Debug mode explicit error message"

    def test_can_manage_contract_rbac_enforcement(self):
        """
        DEF-001:
        CanManageContract strictly restricts write operations to Super Admin,
        Legal Manager, and Procurement Manager per docs/rbac_matrix.md.
        Procurement Executives, Requesters, and Vendors are strictly rejected (False).
        """
        perm = CanManageContract()
        factory = RequestFactory()
        post_request = factory.post("/api/v1/contracts/")

        # Super Admin
        sa = User(email="sa@example.com", is_superuser=True)
        post_request.user = sa
        assert perm.has_permission(post_request, None) is True

        # Legal Manager
        legal_role = Role.objects.get_or_create(
            code=Role.LEGAL_MGR, defaults={"name": "Legal Manager"}
        )[0]
        legal_user = User(email="legal@example.com", role=legal_role)
        post_request.user = legal_user
        assert perm.has_permission(post_request, None) is True

        # Procurement Manager
        pm_role = Role.objects.get_or_create(
            code=Role.PROC_MGR, defaults={"name": "Procurement Manager"}
        )[0]
        pm_user = User(email="pm@example.com", role=pm_role)
        post_request.user = pm_user
        assert perm.has_permission(post_request, None) is True

        # Procurement Executive (must be FALSE for unsafe/write methods)
        pe_role = Role.objects.get_or_create(
            code=Role.PROC_EXEC, defaults={"name": "Procurement Executive"}
        )[0]
        pe_user = User(email="pe@example.com", role=pe_role)
        post_request.user = pe_user
        assert perm.has_permission(post_request, None) is False

        # Requester (must be FALSE)
        req_role = Role.objects.get_or_create(code=Role.REQUESTER, defaults={"name": "Requester"})[
            0
        ]
        req_user = User(email="req@example.com", role=req_role)
        post_request.user = req_user
        assert perm.has_permission(post_request, None) is False

        # SAFE methods (GET) are allowed for authenticated users
        get_request = factory.get("/api/v1/contracts/")
        get_request.user = pe_user
        assert perm.has_permission(get_request, None) is True

    def test_layout_context_proc_exec_mapping(self):
        """
        DEF-004:
        layout_context maps PROC_EXEC to 'base.html' (which embeds proc_exec_sidebar.html).
        """
        factory = RequestFactory()
        request = factory.get("/procurement/")
        pe_role = Role.objects.get_or_create(
            code=Role.PROC_EXEC, defaults={"name": "Procurement Executive"}
        )[0]
        pe_user = User(email="pe@example.com", role=pe_role)
        request.user = pe_user

        ctx = layout_context(request)
        assert ctx.get("base_layout") == "base.html"

    def test_url_namespace_uniqueness_and_login_reversal(self):
        """
        Elimination of duplicate accounts include in config/urls.py:
        Both 'login' and 'accounts:login' resolve to '/login/' without duplicate namespace warnings.
        """
        assert reverse("accounts:login") == "/login/"
        assert reverse("login") == "/login/"

    def test_tc_cpr_018_validate_pr_attachment_with_non_zero_stream_pointer(self):
        """
        DEF-001 / TC-CPR-018:
        Valid PDF whose stream pointer is not at byte 0 (e.g. already partly read by an earlier consumer)
        is uploaded as a PR attachment.
        Steps:
          1. Build a valid PDF upload (starts with %PDF-).
          2. Advance the file pointer (file.seek(4)).
          3. Call validate_pr_attachment(file).
        Expected:
          File accepted: signature check must read from the start of the file (seek(0)),
          and restore pointer afterwards.
        """
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.core.validators import validate_pr_attachment

        valid_pdf = SimpleUploadedFile(
            "quote.pdf",
            b"%PDF-1.4\nTest PDF content with stream pointer advance.",
            content_type="application/pdf",
        )
        valid_pdf.seek(4)
        assert valid_pdf.tell() == 4

        result = validate_pr_attachment(valid_pdf)
        assert result == valid_pdf
        assert valid_pdf.tell() == 4


@pytest.mark.django_db
class TestSixtyDayReportOpenDefectsRemediation:
    def test_ut_3wm_037_no_duplicate_open_exceptions_on_rematch(self):
        from django.utils import timezone

        from apps.budgets.services import allocate_budget_service
        from apps.invoices.models import MatchException, SupplierInvoice
        from apps.invoices.services import create_supplier_invoice_service, run_3_way_match_service
        from apps.orders.models import PurchaseOrder
        from apps.orders.services import generate_purchase_order_service
        from apps.organization.models import CostCenter, FiscalPeriod
        from apps.receipts.services import create_goods_receipt_service
        from apps.vendors.models import Vendor, VendorCategory

        org = Organization.objects.create(name="M37 Org", code="M37-O")
        dept = Department.objects.create(organization=org, name="M37 Dept", code="M37-D")
        cc = CostCenter.objects.create(department=dept, name="M37 CC", code="M37-CC")
        today = timezone.now().date()
        fp = FiscalPeriod.objects.create(
            organization=org,
            year=today.year,
            period_number=1,
            name="FY-M37",
            start_date=today - timezone.timedelta(days=5),
            end_date=today + timezone.timedelta(days=60),
        )
        allocate_budget_service(
            cost_center=cc, fiscal_period=fp, allocated_amount=Decimal("50000.00")
        )
        pe_role, _ = Role.objects.get_or_create(code=Role.PROC_EXEC, defaults={"name": "PE"})
        fin_role, _ = Role.objects.get_or_create(code=Role.FINANCE_AP, defaults={"name": "FIN"})
        rcv_role, _ = Role.objects.get_or_create(
            code=Role.STORES_RECEIVER, defaults={"name": "RCV"}
        )
        pe = User.objects.create_user(
            email="pe_m37@hpe.com", password="Password123!", role=pe_role, organization=org
        )
        fin = User.objects.create_user(
            email="fin_m37@hpe.com", password="Password123!", role=fin_role, organization=org
        )
        rcv = User.objects.create_user(
            email="rcv_m37@hpe.com", password="Password123!", role=rcv_role, organization=org
        )
        cat = VendorCategory.objects.create(name="Cat37", code="CAT37")
        vendor = Vendor.objects.create(
            legal_name="Vendor 37 Ltd",
            vendor_number="VND-M37",
            tax_identification_number="TAX-M37-01",
            category=cat,
            organization=org,
            status=Vendor.STATUS_ACTIVE,
        )
        po = generate_purchase_order_service(
            vendor=vendor,
            cost_center=cc,
            line_items=[
                {"item_description": "Widget", "quantity": 10, "unit_price": Decimal("100.00")}
            ],
            created_by_user=pe,
            initial_status=PurchaseOrder.STATUS_ISSUED,
        )
        po_line = po.lines.first()
        create_goods_receipt_service(
            po=po,
            received_by=rcv,
            receipt_items=[{"po_line": po_line, "quantity_received": 10, "quantity_accepted": 10}],
        )
        inv = create_supplier_invoice_service(
            vendor=vendor,
            po=po,
            invoice_number="INV-M37-01",
            invoice_date=today,
            due_date=today + timezone.timedelta(days=30),
            line_items=[
                {
                    "po_line": po_line,
                    "item_description": "Widget",
                    "quantity": 10,
                    "unit_price": Decimal("130.00"),
                }
            ],
            created_by_user=pe,
        )
        run_3_way_match_service(invoice=inv, user=fin)
        inv.refresh_from_db()
        run_3_way_match_service(invoice=inv, user=fin)
        assert (
            inv.exceptions.filter(
                exception_type=MatchException.TYPE_PRICE_VARIANCE,
                status=MatchException.STATUS_OPEN,
            ).count()
            == 1
        )

    def test_ut_aud_039_unknown_export_type_rejected(self):
        from django.core.exceptions import ValidationError

        from apps.audit.models import AuditLog
        from apps.audit.services import export_auditor_data_service

        aud_role, _ = Role.objects.get_or_create(code=Role.AUDITOR, defaults={"name": "Auditor"})
        aud = User.objects.create_user(
            email="aud_u39@hpe.com", password="Password123!", role=aud_role
        )
        before_logs = AuditLog.objects.filter(action=AuditLog.ACTION_EXPORT).count()
        with pytest.raises((ValueError, ValidationError)):
            export_auditor_data_service(export_type="nonsense", actor=aud)
        assert AuditLog.objects.filter(action=AuditLog.ACTION_EXPORT).count() == before_logs

    def test_ut_pol_004_draft_po_without_lines_cannot_submit(self):
        from django.core.exceptions import ValidationError

        from apps.orders.models import PurchaseOrder
        from apps.orders.services import submit_purchase_order_for_approval_service
        from apps.organization.models import CostCenter
        from apps.vendors.models import Vendor, VendorCategory

        org = Organization.objects.create(name="P04 Org", code="P04-O")
        dept = Department.objects.create(organization=org, name="P04 Dept", code="P04-D")
        cc = CostCenter.objects.create(department=dept, name="P04 CC", code="P04-CC")
        pe_role, _ = Role.objects.get_or_create(code=Role.PROC_EXEC, defaults={"name": "PE"})
        pe = User.objects.create_user(
            email="pe_p04@hpe.com", password="Password123!", role=pe_role, organization=org
        )
        cat = VendorCategory.objects.create(name="Cat04", code="CAT04")
        vendor = Vendor.objects.create(
            legal_name="Vendor 04 Ltd",
            vendor_number="VND-P04",
            tax_identification_number="TAX-P04-01",
            category=cat,
            organization=org,
            status=Vendor.STATUS_ACTIVE,
        )
        po = PurchaseOrder.objects.create(
            po_number="PO-EMPTY-P04",
            vendor=vendor,
            cost_center=cc,
            status=PurchaseOrder.STATUS_DRAFT,
        )
        with pytest.raises(ValidationError):
            submit_purchase_order_for_approval_service(po=po, actor=pe)

    def test_ut_rcs_026_partial_return_tracks_qty_without_notes(self):
        from django.core.exceptions import ValidationError
        from django.utils import timezone

        from apps.budgets.services import allocate_budget_service
        from apps.orders.models import PurchaseOrder
        from apps.orders.services import generate_purchase_order_service
        from apps.organization.models import CostCenter, FiscalPeriod
        from apps.receipts.models import RejectionRecord
        from apps.receipts.services import (
            create_goods_receipt_service,
            process_vendor_return_service,
            record_inspection_service,
        )
        from apps.vendors.models import Vendor, VendorCategory

        org = Organization.objects.create(name="R26 Org", code="R26-O")
        dept = Department.objects.create(organization=org, name="R26 Dept", code="R26-D")
        cc = CostCenter.objects.create(department=dept, name="R26 CC", code="R26-CC")
        today = timezone.now().date()
        fp = FiscalPeriod.objects.create(
            organization=org,
            year=today.year,
            period_number=1,
            name="FY-R26",
            start_date=today - timezone.timedelta(days=5),
            end_date=today + timezone.timedelta(days=60),
        )
        allocate_budget_service(
            cost_center=cc, fiscal_period=fp, allocated_amount=Decimal("50000.00")
        )
        pe_role, _ = Role.objects.get_or_create(code=Role.PROC_EXEC, defaults={"name": "PE"})
        rcv_role, _ = Role.objects.get_or_create(
            code=Role.STORES_RECEIVER, defaults={"name": "RCV"}
        )
        pe = User.objects.create_user(
            email="pe_r26@hpe.com", password="Password123!", role=pe_role, organization=org
        )
        rcv = User.objects.create_user(
            email="rcv_r26@hpe.com", password="Password123!", role=rcv_role, organization=org
        )
        cat = VendorCategory.objects.create(name="Cat26", code="CAT26")
        vendor = Vendor.objects.create(
            legal_name="Vendor 26 Ltd",
            vendor_number="VND-R26",
            tax_identification_number="TAX-R26-01",
            category=cat,
            organization=org,
            status=Vendor.STATUS_ACTIVE,
        )
        po = generate_purchase_order_service(
            vendor=vendor,
            cost_center=cc,
            line_items=[
                {"item_description": "R26 Widget", "quantity": 10, "unit_price": Decimal("50.00")}
            ],
            created_by_user=pe,
            initial_status=PurchaseOrder.STATUS_ISSUED,
        )
        grn = create_goods_receipt_service(
            po=po,
            received_by=rcv,
            receipt_items=[
                {"po_line": po.lines.first(), "quantity_received": 10, "quantity_accepted": 10}
            ],
        )
        rline = grn.lines.first()
        record_inspection_service(
            receipt=grn,
            inspected_by=rcv,
            inspection_items=[
                {
                    "receipt_line_id": str(rline.id),
                    "passed": False,
                    "rejected_quantity": Decimal("4.00"),
                    "rejection_reason": "Four units damaged during shipment",
                }
            ],
        )
        rr = RejectionRecord.objects.get(receipt_line=rline)
        process_vendor_return_service(
            returned_by=rcv, rejection_record=rr, return_quantity=Decimal("1.00")
        )
        rr.refresh_from_db()
        assert rr.returned_to_vendor is False
        process_vendor_return_service(
            returned_by=rcv, rejection_record=rr, return_quantity=Decimal("3.00")
        )
        rr.refresh_from_db()
        assert rr.returned_to_vendor is True
        with pytest.raises(ValidationError):
            process_vendor_return_service(
                returned_by=rcv, rejection_record=rr, return_quantity=Decimal("1.00")
            )

    def test_ut_scr_019_scorecard_recomputes_composite_on_resave(self):
        from apps.scorecards.models import VendorScorecard
        from apps.vendors.models import Vendor, VendorCategory

        org = Organization.objects.create(name="S19 Org", code="S19-O")
        pm_role, _ = Role.objects.get_or_create(code=Role.PROC_MGR, defaults={"name": "PM"})
        pm = User.objects.create_user(
            email="pm_s19@hpe.com", password="Password123!", role=pm_role, organization=org
        )
        cat = VendorCategory.objects.create(name="Cat19", code="CAT19")
        vendor = Vendor.objects.create(
            legal_name="Vendor 19 Ltd",
            vendor_number="VND-S19",
            tax_identification_number="TAX-S19-01",
            category=cat,
            organization=org,
            status=Vendor.STATUS_ACTIVE,
        )
        card = VendorScorecard.objects.create(
            vendor=vendor,
            evaluation_period="Q1-S19",
            evaluated_by=pm,
            delivery_score=Decimal("100.00"),
        )
        assert card.composite_score == Decimal("100.00")
        card.delivery_score = Decimal("50.00")
        card.save()
        card.refresh_from_db()
        assert card.composite_score == Decimal("50.00")

    def test_ut_vim_018_csv_import_does_not_activate_before_kyc(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.vendors.models import Vendor, VendorCategory
        from apps.vendors.services import bulk_import_vendors_from_csv_service

        org = Organization.objects.create(name="V18 Org", code="V18-O")
        pe_role, _ = Role.objects.get_or_create(code=Role.PROC_EXEC, defaults={"name": "PE"})
        pe = User.objects.create_user(
            email="pe_v18@hpe.com", password="Password123!", role=pe_role, organization=org
        )
        VendorCategory.objects.create(name="Cat18", code="CAT18")
        csv_file = SimpleUploadedFile(
            "vendors.csv",
            b"Legal Name,Tax ID,Category Code,Contact Email\nFresh Import Ltd,TAX-IMP-18,CAT18,imp18@test.com\n",
            content_type="text/csv",
        )
        created, errs = bulk_import_vendors_from_csv_service(
            csv_file=csv_file, target_org=org, actor=pe
        )
        assert created == 1 and errs == []
        v = Vendor.objects.get(legal_name="Fresh Import Ltd")
        assert v.status != Vendor.STATUS_ACTIVE
        assert v.is_event_eligible is False

    def test_ut_vky_025_reviewed_doc_cannot_be_flipped(self):
        from django.core.exceptions import ValidationError
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.vendors.models import Vendor, VendorCategory, VendorDocument
        from apps.vendors.services import verify_vendor_document_decision_service

        org = Organization.objects.create(name="K25 Org", code="K25-O")
        leg_role, _ = Role.objects.get_or_create(code=Role.LEGAL_MGR, defaults={"name": "Legal"})
        legal = User.objects.create_user(
            email="leg_k25@hpe.com", password="Password123!", role=leg_role, organization=org
        )
        cat = VendorCategory.objects.create(name="CatK25", code="CATK25")
        vendor = Vendor.objects.create(
            legal_name="Submitted KYC Vendor Ltd",
            vendor_number="VND-K25",
            tax_identification_number="TAX-K25-01",
            category=cat,
            organization=org,
            status=Vendor.STATUS_SUBMITTED,
        )
        doc = VendorDocument.objects.create(
            vendor=vendor,
            document_type=VendorDocument.DOC_TYPE_PAN,
            title="Submitted PAN",
            file=SimpleUploadedFile("span.pdf", b"%PDF-1.4 test"),
            status=VendorDocument.STATUS_PENDING,
        )
        verify_vendor_document_decision_service(
            document=doc, reviewer=legal, decision="REJECT", notes="Blurry scan"
        )
        with pytest.raises(ValidationError):
            verify_vendor_document_decision_service(
                document=doc, reviewer=legal, decision="VERIFY", notes="Attempt flip"
            )
