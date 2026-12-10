import uuid
from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.approvals.models import ApprovalAction
from apps.budgets.models import Budget, SpendLedger
from apps.contracts.models import Contract
from apps.invoices.models import MatchException, SupplierInvoice
from apps.orders.models import POLine, PurchaseOrder
from apps.orders.selectors import scope_purchase_orders_queryset
from apps.organization.models import CostCenter, Department, FiscalPeriod, Organization
from apps.reports.models import ExportJob
from apps.requisitions.models import PurchaseRequisition
from apps.sourcing.models import SourcingEvent
from apps.vendors.models import Vendor, VendorCategory, VendorRiskRecord


@pytest.fixture
def rbac_remediation_world(db):
    org_a = Organization.objects.create(name="Org Alpha", code="ORG-A")
    org_b = Organization.objects.create(name="Org Beta", code="ORG-B")

    dept_a1 = Department.objects.create(organization=org_a, name="IT", code="IT-A")
    dept_a2 = Department.objects.create(organization=org_a, name="HR", code="HR-A")
    dept_b1 = Department.objects.create(organization=org_b, name="Ops", code="OPS-B")

    cc_a1 = CostCenter.objects.create(department=dept_a1, code="CC-A1", name="IT Infra")
    cc_a2 = CostCenter.objects.create(department=dept_a2, code="CC-A2", name="HR Ops")
    cc_b1 = CostCenter.objects.create(department=dept_b1, code="CC-B1", name="Ops Center")

    today = timezone.now().date()
    fp_a = FiscalPeriod.objects.create(
        organization=org_a,
        year=today.year,
        period_number=1,
        name=f"FY{today.year}-A1",
        start_date=today - timezone.timedelta(days=30),
        end_date=today + timezone.timedelta(days=300),
        is_closed=False,
    )
    Budget.objects.create(
        cost_center=cc_a1, fiscal_period=fp_a, allocated_amount=Decimal("500000.00")
    )

    cat = VendorCategory.objects.create(name="Hardware", code="HW-RBAC")
    vendor_a = Vendor.objects.create(
        legal_name="Alpha Supplier Ltd",
        vendor_number="V-ALPHA-01",
        tax_identification_number="TIN-ALPHA-01",
        category=cat,
        status=Vendor.STATUS_ACTIVE,
        email="alpha@supplier.test",
        address="1 Alpha Way",
        organization=org_a,
    )
    vendor_b = Vendor.objects.create(
        legal_name="Beta Supplier Ltd",
        vendor_number="V-BETA-01",
        tax_identification_number="TIN-BETA-01",
        category=cat,
        status=Vendor.STATUS_ACTIVE,
        email="beta@supplier.test",
        address="2 Beta Way",
        organization=org_b,
    )

    role_map = {}
    for code in [
        Role.SUPER_ADMIN,
        Role.REQUESTER,
        Role.DEPT_APPROVER,
        Role.PROC_EXEC,
        Role.PROC_MGR,
        Role.FINANCE_AP,
        Role.STORES_RECEIVER,
        Role.LEGAL_MGR,
        Role.AUDITOR,
        Role.VENDOR_USER,
    ]:
        role_map[code], _ = Role.objects.get_or_create(code=code, defaults={"name": code})

    users = {}
    for code in role_map:
        users[code] = User.objects.create_user(
            email=f"{code.lower()}@orga.test",
            password="Password123!",
            role=role_map[code],
            organization=org_a,
            department=dept_a1 if code in (Role.REQUESTER, Role.DEPT_APPROVER) else None,
            cost_center=cc_a1 if code == Role.REQUESTER else None,
            vendor=vendor_a if code == Role.VENDOR_USER else None,
            is_staff=(code == Role.SUPER_ADMIN),
            is_superuser=False,
        )

    users["NO_ROLE"] = User.objects.create_user(
        email="norole@orga.test",
        password="Password123!",
        role=None,
        organization=org_a,
        is_superuser=False,
    )
    users["ORG_B_REQ"] = User.objects.create_user(
        email="req@orgb.test",
        password="Password123!",
        role=role_map[Role.REQUESTER],
        organization=org_b,
        department=dept_b1,
        cost_center=cc_b1,
    )
    users["ORG_B_FINANCE"] = User.objects.create_user(
        email="fin@orgb.test",
        password="Password123!",
        role=role_map[Role.FINANCE_AP],
        organization=org_b,
    )
    users["ORG_A_ORGWIDE_APPROVER"] = User.objects.create_user(
        email="orgapprover@orga.test",
        password="Password123!",
        role=role_map[Role.DEPT_APPROVER],
        organization=org_a,
        department=None,
    )

    pr_a = PurchaseRequisition.objects.create(
        pr_number="PR-A-001",
        title="Org A Pending PR",
        justification="Need servers",
        requester=users[Role.REQUESTER],
        department=dept_a1,
        cost_center=cc_a1,
        total_amount=Decimal("5000.00"),
        requested_delivery_date=today + timezone.timedelta(days=14),
        status=PurchaseRequisition.STATUS_BUDGET_REVIEW,
    )
    pr_b = PurchaseRequisition.objects.create(
        pr_number="PR-B-001",
        title="Org B Pending PR",
        justification="Need switches",
        requester=users["ORG_B_REQ"],
        department=dept_b1,
        cost_center=cc_b1,
        total_amount=Decimal("7000.00"),
        requested_delivery_date=today + timezone.timedelta(days=14),
        status=PurchaseRequisition.STATUS_BUDGET_REVIEW,
    )

    po_a1 = PurchaseOrder.objects.create(
        po_number="PO-A1-001",
        version=1,
        vendor=vendor_a,
        cost_center=cc_a1,
        requisition=pr_a,
        status=PurchaseOrder.STATUS_ISSUED,
        subtotal=Decimal("1000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("1000.00"),
    )
    po_a1_line = POLine.objects.create(
        po=po_a1,
        item_description="Server Node",
        quantity=Decimal("1.00"),
        unit_price=Decimal("1000.00"),
        line_total=Decimal("1000.00"),
    )
    po_a2 = PurchaseOrder.objects.create(
        po_number="PO-A2-001",
        version=1,
        vendor=vendor_a,
        cost_center=cc_a2,
        status=PurchaseOrder.STATUS_ISSUED,
        subtotal=Decimal("2000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("2000.00"),
    )
    po_b1 = PurchaseOrder.objects.create(
        po_number="PO-B1-001",
        version=1,
        vendor=vendor_b,
        cost_center=cc_b1,
        status=PurchaseOrder.STATUS_ISSUED,
        subtotal=Decimal("3000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("3000.00"),
    )

    inv_b = SupplierInvoice.objects.create(
        invoice_number="INV-BETA-001",
        vendor=vendor_b,
        po=po_b1,
        invoice_date=today,
        due_date=today + timezone.timedelta(days=30),
        subtotal=Decimal("3000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("3000.00"),
        status=SupplierInvoice.STATUS_RECEIVED,
    )
    contract_a = Contract.objects.create(
        contract_number="CON-A-001",
        title="Alpha MSA",
        vendor=vendor_a,
        contract_value=Decimal("10000.00"),
        start_date=today,
        end_date=today + timezone.timedelta(days=365),
        status=Contract.STATUS_DRAFT,
        contract_owner=users[Role.LEGAL_MGR],
    )

    return {
        "org_a": org_a,
        "org_b": org_b,
        "vendor_a": vendor_a,
        "vendor_b": vendor_b,
        "users": users,
        "pr_a": pr_a,
        "pr_b": pr_b,
        "po_a1": po_a1,
        "po_a1_line": po_a1_line,
        "po_a2": po_a2,
        "po_b1": po_b1,
        "inv_b": inv_b,
        "contract_a": contract_a,
    }


@pytest.mark.django_db
class TestNonUuidRoutesNeverReturn500:
    @pytest.mark.parametrize(
        "role_code",
        [
            Role.SUPER_ADMIN,
            Role.PROC_EXEC,
            Role.PROC_MGR,
            Role.FINANCE_AP,
            Role.STORES_RECEIVER,
            Role.AUDITOR,
        ],
    )
    @pytest.mark.parametrize("path", ["/invoices/matching/", "/invoices/1/"])
    def test_invoices_non_uuid_returns_404_for_permitted_roles(
        self, rbac_remediation_world, role_code, path
    ):
        client = Client()
        client.force_login(rbac_remediation_world["users"][role_code])
        resp = client.get(path)
        assert resp.status_code == 404

    @pytest.mark.parametrize(
        "role_code",
        [Role.REQUESTER, Role.DEPT_APPROVER, Role.LEGAL_MGR, Role.VENDOR_USER],
    )
    @pytest.mark.parametrize("path", ["/invoices/matching/", "/invoices/1/"])
    def test_invoices_non_uuid_preserves_403_for_denied_roles(
        self, rbac_remediation_world, role_code, path
    ):
        client = Client()
        client.force_login(rbac_remediation_world["users"][role_code])
        resp = client.get(path)
        assert resp.status_code == 403

    def test_other_invoice_action_and_sibling_non_uuid_routes_return_404(
        self, rbac_remediation_world
    ):
        client = Client()
        client.force_login(rbac_remediation_world["users"][Role.FINANCE_AP])
        for path in [
            "/invoices/exceptions/not-a-uuid/",
            "/invoices/ready/1/pay/",
            "/invoices/1/validate/",
            "/invoices/1/approve/",
            "/invoices/1/reject/",
            "/invoices/1/request-correction/",
            "/invoices/grn/1/",
        ]:
            assert client.get(path).status_code == 404
        assert client.post("/invoices/exceptions/1/resolve/").status_code == 404

        # Cross-org invoice action returns 404 rather than mutating another org's invoice
        inv_b = rbac_remediation_world["inv_b"]
        assert client.post(f"/invoices/{inv_b.id}/validate/").status_code == 404
        assert client.post(f"/invoices/{inv_b.id}/approve/").status_code == 404

        # Scorecards <str:vendor_id> returns 404 for malformed UUID (not 500)
        client.force_login(rbac_remediation_world["users"][Role.AUDITOR])
        assert client.get("/scorecards/vendor/not-a-uuid/").status_code == 404

        # Contract milestone / obligation <str:*_id> returns 404 for malformed UUID
        con = rbac_remediation_world["contract_a"]
        client.force_login(rbac_remediation_world["users"][Role.LEGAL_MGR])
        assert client.post(f"/contracts/{con.id}/milestone/1/complete/").status_code == 404
        assert client.post(f"/contracts/{con.id}/obligation/1/fulfill/").status_code == 404


@pytest.mark.django_db
class TestApprovalsInboxHardening:
    @pytest.mark.parametrize(
        "denied_role",
        [Role.STORES_RECEIVER, Role.PROC_EXEC, Role.AUDITOR, Role.VENDOR_USER, "NO_ROLE"],
    )
    def test_approvals_inbox_denies_unauthorized_roles_with_403(
        self, rbac_remediation_world, denied_role
    ):
        client = Client()
        client.force_login(rbac_remediation_world["users"][denied_role])
        assert client.get("/approvals/").status_code == 403
        assert client.get("/approvals/inbox/").status_code == 403
        assert client.get("/approvals/delegation/").status_code == 403

    def test_approvals_inbox_permits_valid_roles_and_isolates_finance_by_org(
        self, rbac_remediation_world
    ):
        pr_a = rbac_remediation_world["pr_a"]
        pr_b = rbac_remediation_world["pr_b"]

        client = Client()
        # Finance AP in Org A sees Org A PR only (never Org B PR)
        client.force_login(rbac_remediation_world["users"][Role.FINANCE_AP])
        resp = client.get("/approvals/")
        assert resp.status_code == 200
        html = resp.content.decode()
        assert pr_a.pr_number in html
        assert pr_b.pr_number not in html

        # Finance AP in Org A cannot POST approval on Org B PR
        client.post(
            "/approvals/inbox/",
            data={"pr_id": str(pr_b.id), "action": "APPROVED", "comments": "Cross-org test"},
        )
        pr_b.refresh_from_db()
        assert pr_b.status == PurchaseRequisition.STATUS_BUDGET_REVIEW

        # Proc Mgr redirects cleanly, Requester & Dept Approver & Legal keep access
        client.force_login(rbac_remediation_world["users"][Role.PROC_MGR])
        assert client.get("/approvals/").status_code == 302

        for allowed in [Role.DEPT_APPROVER, Role.LEGAL_MGR, Role.REQUESTER, Role.SUPER_ADMIN]:
            client.force_login(rbac_remediation_world["users"][allowed])
            assert client.get("/approvals/inbox/").status_code == 200

    def test_delegation_view_blocks_requester_and_scopes_candidates_by_org(
        self, rbac_remediation_world
    ):
        client = Client()
        client.force_login(rbac_remediation_world["users"][Role.REQUESTER])
        assert client.get("/approvals/delegation/").status_code == 403

        client.force_login(rbac_remediation_world["users"][Role.DEPT_APPROVER])
        resp = client.get("/approvals/delegation/")
        assert resp.status_code == 200
        candidates = list(resp.context["eligible_delegates"])
        assert rbac_remediation_world["users"]["ORG_B_FINANCE"] not in candidates
        assert rbac_remediation_world["users"][Role.FINANCE_AP] in candidates


@pytest.mark.django_db
class TestReportsHubHardening:
    @pytest.mark.parametrize(
        "denied_role",
        [Role.REQUESTER, Role.DEPT_APPROVER, Role.VENDOR_USER, "NO_ROLE"],
    )
    def test_reports_hub_and_generate_deny_requester_approver_vendor_and_norole(
        self, rbac_remediation_world, denied_role
    ):
        client = Client()
        client.force_login(rbac_remediation_world["users"][denied_role])
        assert client.get("/reports/").status_code == 403
        assert client.get("/reports/hub/").status_code == 403
        assert (
            client.post(
                "/reports/generate/",
                data={"report_type": "spend_analytics", "format_type": "CSV"},
            ).status_code
            == 403
        )

    def test_reports_hub_filters_modules_and_blocks_cross_domain_export(
        self, rbac_remediation_world
    ):
        client = Client()

        # Stores sees receipt/PO reports only, blocked from spend_analytics & audit_log
        client.force_login(rbac_remediation_world["users"][Role.STORES_RECEIVER])
        stores_resp = client.get("/reports/hub/")
        assert stores_resp.status_code == 200
        stores_html = stores_resp.content.decode()
        assert 'value="receipt_rejection"' in stores_html
        assert 'value="spend_analytics"' not in stores_html
        assert 'value="audit_log"' not in stores_html

        before_jobs = ExportJob.objects.count()
        assert (
            client.post(
                reverse("generate_report"),
                data={"report_type": "spend_analytics", "format_type": "CSV"},
            ).status_code
            == 403
        )
        assert ExportJob.objects.count() == before_jobs
        assert (
            client.post(
                reverse("generate_report"),
                data={"report_type": "receipt_rejection", "format_type": "CSV"},
            ).status_code
            == 302
        )

        # Legal sees contract reports, blocked from spend_analytics & invoice_exception_aging
        client.force_login(rbac_remediation_world["users"][Role.LEGAL_MGR])
        legal_html = client.get("/reports/").content.decode()
        assert 'value="contract_expiry"' in legal_html
        assert 'value="spend_analytics"' not in legal_html
        assert (
            client.post(
                reverse("generate_report"),
                data={"report_type": "invoice_exception_aging", "format_type": "CSV"},
            ).status_code
            == 403
        )

        # Finance AP, Proc Exec, Proc Mgr, Auditor get 200 on hub
        for role_code in [
            Role.FINANCE_AP,
            Role.PROC_EXEC,
            Role.PROC_MGR,
            Role.AUDITOR,
            Role.SUPER_ADMIN,
        ]:
            client.force_login(rbac_remediation_world["users"][role_code])
            assert client.get("/reports/").status_code == 200


@pytest.mark.django_db
class TestVendorFallbackAndApproverPOScoping:
    def test_org_bound_superadmin_vendor_portal_never_falls_back_to_other_org(
        self, rbac_remediation_world
    ):
        org_b = rbac_remediation_world["org_b"]
        role_sa = Role.objects.get(code=Role.SUPER_ADMIN)
        # Create an Org C with zero vendors so only Org A and Org B vendors exist
        org_c = Organization.objects.create(name="Org Empty", code="ORG-C")
        org_c_admin = User.objects.create_user(
            email="sa@orgc.test",
            password="Password123!",
            role=role_sa,
            organization=org_c,
            is_staff=True,
            is_superuser=False,
        )
        client = Client()
        client.force_login(org_c_admin)
        resp = client.get("/vendor/")
        assert resp.status_code == 200
        # Org C admin must NOT see Org A's vendor or Org B's vendor
        html = resp.content.decode()
        assert rbac_remediation_world["vendor_a"].legal_name not in html
        assert rbac_remediation_world["vendor_b"].legal_name not in html

        # Global platform admin retains access
        client.force_login(rbac_remediation_world["users"][Role.SUPER_ADMIN])
        assert client.get("/vendor/").status_code == 200
        assert org_b  # silence unused warning cleanly

    def test_dept_approver_po_queryset_scoped_to_department_when_assigned(
        self, rbac_remediation_world
    ):
        dept_approver = rbac_remediation_world["users"][Role.DEPT_APPROVER]
        org_wide_approver = rbac_remediation_world["users"]["ORG_A_ORGWIDE_APPROVER"]
        po_a1 = rbac_remediation_world["po_a1"]
        po_a2 = rbac_remediation_world["po_a2"]
        po_b1 = rbac_remediation_world["po_b1"]

        dept_pos = list(scope_purchase_orders_queryset(PurchaseOrder.objects.all(), dept_approver))
        assert po_a1 in dept_pos
        assert po_a2 not in dept_pos
        assert po_b1 not in dept_pos

        org_pos = list(
            scope_purchase_orders_queryset(PurchaseOrder.objects.all(), org_wide_approver)
        )
        assert po_a1 in org_pos
        assert po_a2 in org_pos
        assert po_b1 not in org_pos


@pytest.mark.django_db
class TestApiRbacReportRemediations:
    """API-level RBAC guards for ExportJob, ApprovalAction, SpendLedger, Sourcing notes, and RiskRecords."""

    @pytest.mark.parametrize(
        "denied_role",
        [
            Role.PROC_MGR,
            Role.FINANCE_AP,
            Role.DEPT_APPROVER,
            Role.LEGAL_MGR,
            Role.STORES_RECEIVER,
            Role.PROC_EXEC,
            Role.REQUESTER,
            Role.VENDOR_USER,
        ],
    )
    def test_api_export_jobs_deny_non_admin_non_auditor_roles(
        self, rbac_remediation_world, denied_role
    ):
        owner = rbac_remediation_world["users"][Role.AUDITOR]
        job = ExportJob.objects.create(
            report_type="audit_log",
            export_format="CSV",
            status="COMPLETED",
            requested_by=owner,
        )
        client = APIClient()
        client.force_authenticate(user=rbac_remediation_world["users"][denied_role])

        assert client.get("/api/v1/reports/exports/").status_code == 403
        assert (
            client.post(
                "/api/v1/reports/exports/",
                {"report_type": "spend_analytics", "export_format": "CSV"},
                format="json",
            ).status_code
            == 403
        )
        for target_id in [str(job.id), str(uuid.uuid4())]:
            assert client.get(f"/api/v1/reports/exports/{target_id}/").status_code == 403
            assert (
                client.put(f"/api/v1/reports/exports/{target_id}/", {}, format="json").status_code
                == 403
            )
            assert (
                client.patch(f"/api/v1/reports/exports/{target_id}/", {}, format="json").status_code
                == 403
            )
            assert client.delete(f"/api/v1/reports/exports/{target_id}/").status_code == 403

    @pytest.mark.parametrize("allowed_role", [Role.SUPER_ADMIN, Role.AUDITOR])
    def test_api_export_jobs_permit_admin_and_auditor(self, rbac_remediation_world, allowed_role):
        client = APIClient()
        client.force_authenticate(user=rbac_remediation_world["users"][allowed_role])
        assert client.get("/api/v1/reports/exports/").status_code == 200
        assert client.post("/api/v1/reports/exports/", {}, format="json").status_code == 400

    @pytest.mark.parametrize(
        "denied_role",
        [
            Role.LEGAL_MGR,
            Role.PROC_EXEC,
            Role.STORES_RECEIVER,
            Role.REQUESTER,
            Role.AUDITOR,
            Role.VENDOR_USER,
            "NO_ROLE",
        ],
    )
    def test_approval_actions_deny_unauthorized_roles_before_lookup(
        self, rbac_remediation_world, denied_role
    ):
        pr_a = rbac_remediation_world["pr_a"]
        action = ApprovalAction.objects.create(
            target_object_id=pr_a.id,
            target_model_name="PurchaseRequisition",
            actor=rbac_remediation_world["users"][Role.DEPT_APPROVER],
            action=ApprovalAction.ACTION_APPROVE,
            comments="Step 1",
            previous_state=PurchaseRequisition.STATUS_SUBMITTED,
            new_state=PurchaseRequisition.STATUS_BUDGET_REVIEW,
        )
        client = APIClient()
        client.force_authenticate(user=rbac_remediation_world["users"][denied_role])

        for target_id in [str(action.id), str(uuid.uuid4())]:
            for verb in ["approve", "reject", "comment"]:
                resp = client.post(
                    f"/api/v1/approvals/actions/{target_id}/{verb}/",
                    {"comment": "Attempted override", "reason": "Attempted override"},
                    format="json",
                )
                assert resp.status_code == 403

    @pytest.mark.parametrize(
        "denied_role", [Role.LEGAL_MGR, Role.STORES_RECEIVER, Role.VENDOR_USER]
    )
    def test_spend_ledger_denies_legal_stores_and_vendor(self, rbac_remediation_world, denied_role):
        budget = Budget.objects.get(cost_center=rbac_remediation_world["po_a1"].cost_center)
        entry = SpendLedger.objects.create(
            budget=budget,
            entry_type=SpendLedger.ENTRY_RESERVATION,
            amount=Decimal("250.00"),
            reference_number="PR-A-001",
            description="Test ledger entry",
        )
        client = APIClient()
        client.force_authenticate(user=rbac_remediation_world["users"][denied_role])

        assert client.get("/api/v1/budgets/ledger/").status_code == 403
        assert client.get(f"/api/v1/budgets/ledger/{entry.id}/").status_code == 403
        assert client.get(f"/api/v1/budgets/ledger/{uuid.uuid4()}/").status_code == 403

    def test_sourcing_negotiation_notes_deny_auditor_before_lookup(self, rbac_remediation_world):
        now = timezone.now()
        event = SourcingEvent.objects.create(
            event_number="RFQ-RBAC-001",
            title="Sealed Negotiation Test",
            event_type=SourcingEvent.TYPE_RFQ,
            requisition=rbac_remediation_world["pr_a"],
            status=SourcingEvent.STATUS_COMMERCIAL_REVIEW,
            bid_start_date=now - timezone.timedelta(days=5),
            bid_end_date=now - timezone.timedelta(days=1),
            description="Test sourcing event",
            technical_requirements="Tech",
            commercial_requirements="Comm",
            required_documents="Docs",
            technical_weight=Decimal("60.00"),
            commercial_weight=Decimal("40.00"),
        )
        client = APIClient()
        client.force_authenticate(user=rbac_remediation_world["users"][Role.AUDITOR])

        for target_id in [str(event.id), str(uuid.uuid4())]:
            assert (
                client.get(
                    f"/api/v1/sourcing-events/events/{target_id}/negotiation-notes/"
                ).status_code
                == 403
            )
            assert (
                client.post(
                    f"/api/v1/sourcing-events/events/{target_id}/negotiation-notes/",
                    {},
                    format="json",
                ).status_code
                == 403
            )

        client.force_authenticate(user=rbac_remediation_world["users"][Role.PROC_EXEC])
        assert (
            client.get(f"/api/v1/sourcing-events/events/{event.id}/negotiation-notes/").status_code
            == 200
        )

    def test_vendor_risk_record_delete_restricted_to_super_admin(self, rbac_remediation_world):
        record = VendorRiskRecord.objects.create(
            vendor=rbac_remediation_world["vendor_a"],
            risk_level=VendorRiskRecord.RISK_LEVEL_LOW,
            risk_flags=[],
            assessment_notes="Immutable risk record",
            assessed_by=rbac_remediation_world["users"][Role.PROC_MGR],
        )
        client = APIClient()
        for denied_role in [Role.PROC_MGR, Role.PROC_EXEC]:
            client.force_authenticate(user=rbac_remediation_world["users"][denied_role])
            assert client.delete(f"/api/v1/vendors/risk-records/{record.id}/").status_code == 403
            assert client.delete(f"/api/v1/vendors/risk-records/{uuid.uuid4()}/").status_code == 403

        client.force_authenticate(user=rbac_remediation_world["users"][Role.SUPER_ADMIN])
        assert client.delete(f"/api/v1/vendors/risk-records/{record.id}/").status_code == 204
