"""
Regression guards for all performance bottlenecks identified in the 1-VU Render benchmark:
- PERF-001: Signed-in /health DB/session bypass, CONN_MAX_AGE for DATABASE_URL, cached Role/org lookups, static max-age
- PERF-002 / PERF-003: Receipt report N+1 rejection lookup and duplicate report computation
- PERF-004: PurchaseOrderSerializer N+1 counts/amendments
- PERF-005: Contracts, Sourcing Events, Vendors, Requisitions, ApprovalPolicies N+1 queries
- PERF-006: Approvals Inbox per-row evaluate_approval_chain / ApprovalAction / User N+1 queries
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.approvals.models import ApprovalAction, ApprovalPolicy, ApprovalStep
from apps.audit.models import AuditLog
from apps.budgets.models import Budget, SpendLedger
from apps.contracts.models import Contract, ContractDocument, ContractVersion
from apps.invoices.models import SupplierInvoice
from apps.orders.models import DeliverySchedule, POAmendment, POLine, PurchaseOrder
from apps.organization.models import CostCenter, Department, FiscalPeriod, Organization
from apps.receipts.models import GoodsReceipt, ReceiptLine, RejectionRecord
from apps.requisitions.models import PRLine, PurchaseRequisition
from apps.scorecards.models import VendorScorecard
from apps.sourcing.models import BidInvite, SourcingEvent, VendorBid
from apps.vendors.models import Vendor, VendorCategory, VendorRiskRecord


@pytest.fixture
def perf_org_setup(db):
    cache.clear()
    org = Organization.objects.create(name="Perf Org", code="PERF-ORG")
    dept = Department.objects.create(organization=org, name="Engineering", code="ENG-PERF")
    cc = CostCenter.objects.create(department=dept, code="CC-PERF-01", name="Eng CC")
    today = timezone.now().date()
    fp = FiscalPeriod.objects.create(
        organization=org,
        year=today.year,
        period_number=1,
        name=f"FY{today.year}",
        start_date=today - timedelta(days=30),
        end_date=today + timedelta(days=300),
        is_closed=False,
    )
    Budget.objects.create(
        cost_center=cc,
        fiscal_period=fp,
        allocated_amount=Decimal("1000000.00"),
    )

    sa_role, _ = Role.objects.get_or_create(code=Role.SUPER_ADMIN, defaults={"name": "Super Admin"})
    app_role, _ = Role.objects.get_or_create(
        code=Role.DEPT_APPROVER, defaults={"name": "Department Approver"}
    )
    req_role, _ = Role.objects.get_or_create(code=Role.REQUESTER, defaults={"name": "Requester"})
    stores_role, _ = Role.objects.get_or_create(
        code=Role.STORES_RECEIVER, defaults={"name": "Stores Receiver"}
    )

    superadmin = User.objects.create_user(
        email="perf_sa@example.com",
        password="Password123!",
        role=sa_role,
        organization=org,
    )
    superadmin.is_superuser = True
    superadmin.is_staff = True
    User.objects.filter(pk=superadmin.pk).update(is_superuser=True, is_staff=True)
    superadmin.refresh_from_db()

    approver = User.objects.create_user(
        email="perf_approver@example.com",
        password="Password123!",
        role=app_role,
        organization=org,
        department=dept,
    )
    requester = User.objects.create_user(
        email="perf_requester@example.com",
        password="Password123!",
        role=req_role,
        organization=org,
        department=dept,
        cost_center=cc,
    )
    stores = User.objects.create_user(
        email="perf_stores@example.com",
        password="Password123!",
        role=stores_role,
        organization=org,
    )
    cat = VendorCategory.objects.create(name="Hardware", code="HW-PERF")
    return {
        "org": org,
        "dept": dept,
        "cc": cc,
        "fp": fp,
        "superadmin": superadmin,
        "approver": approver,
        "requester": requester,
        "stores": stores,
        "cat": cat,
        "app_role": app_role,
    }


@pytest.mark.django_db
def test_perf_001_health_signed_in_executes_zero_queries(perf_org_setup):
    """Signed-in requests to /health must not touch DB, sessions, or User/Role tables."""
    client = Client()
    client.force_login(perf_org_setup["requester"])

    with CaptureQueriesContext(connection) as ctx:
        resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "healthy"}
    assert (
        len(ctx.captured_queries) == 0
    ), f"Signed-in /health executed {len(ctx.captured_queries)} DB queries: {ctx.captured_queries}"


@pytest.mark.django_db
def test_perf_001_role_code_and_effective_org_do_not_repeat_queries(perf_org_setup):
    """Repeated User.role_code and User.effective_organization reads must not re-query DB."""
    sa_no_org = User.objects.create_user(
        email="perf_global_sa@example.com",
        password="Password123!",
        role=perf_org_setup["superadmin"].role,
    )
    fresh = User.objects.get(pk=sa_no_org.pk)
    cache.clear()

    # First read populates cache; subsequent reads on a newly fetched User hit cache (0 role queries).
    _ = fresh.role_code
    fresh2 = User.objects.get(pk=sa_no_org.pk)
    with CaptureQueriesContext(connection) as ctx_role:
        assert fresh2.role_code == Role.SUPER_ADMIN
        assert fresh2.role_code == Role.SUPER_ADMIN
    assert (
        len(ctx_role.captured_queries) == 0
    ), f"Cached role_code should execute 0 queries, got {len(ctx_role.captured_queries)}"

    # effective_organization fallback queries at most once per User instance
    _ = fresh2.effective_organization
    with CaptureQueriesContext(connection) as ctx_org:
        _ = fresh2.effective_organization
        _ = fresh2.effective_organization
    assert len(ctx_org.captured_queries) == 0


def test_perf_001_and_imp_05_settings_hardening(monkeypatch):
    """Verify production settings configure DB connection pooling and static max-age."""
    import environ

    env = environ.Env()
    db_cfg = env.db_url_config("postgres://localhost:5432/app")
    assert db_cfg.get("CONN_MAX_AGE", 0) == 0  # confirms why base.py must explicitly set it

    monkeypatch.setenv("DJANGO_ALLOWED_HOSTS", "example.com")
    from config.settings import prod, staging

    assert prod.WHITENOISE_MAX_AGE >= 86400
    assert staging.WHITENOISE_MAX_AGE >= 86400
    assert settings.WHITENOISE_MAX_AGE >= 86400  # test.py runs with DEBUG=False


def test_imp_05_whitenoise_cache_control_header():
    """Static files served in DEBUG=False must carry positive Cache-Control max-age."""
    client = Client()
    with override_settings(DEBUG=False):
        resp = client.get("/static/css/style.css")
    assert resp.status_code == 200
    cc_header = resp.get("Cache-Control", "")
    assert "max-age=0" not in cc_header
    assert "max-age=" in cc_header


@pytest.mark.django_db
def test_perf_002_and_perf_003_receipt_reports_and_page_have_no_n_plus_1(perf_org_setup):
    """Receipt report APIs and delivery performance page must stay O(1) in query count."""
    cat = perf_org_setup["cat"]
    org = perf_org_setup["org"]
    cc = perf_org_setup["cc"]
    stores = perf_org_setup["stores"]
    vendor = Vendor.objects.create(
        organization=org,
        legal_name="Receipt Perf Vendor",
        vendor_number="VND-REC-001",
        category=cat,
        status=Vendor.STATUS_ACTIVE,
    )
    po = PurchaseOrder.objects.create(
        po_number="PO-REC-001",
        vendor=vendor,
        cost_center=cc,
        total_amount=Decimal("1000.00"),
        status=PurchaseOrder.STATUS_ISSUED,
        created_by=stores,
    )
    po_line = POLine.objects.create(
        po=po,
        item_description="Server Rack",
        quantity=Decimal("100.00"),
        unit_price=Decimal("10.00"),
    )
    DeliverySchedule.objects.create(
        po=po,
        po_line=po_line,
        expected_delivery_date=date.today(),
        quantity_expected=Decimal("100.00"),
    )

    for i in range(15):
        grn = GoodsReceipt.objects.create(
            grn_number=f"GRN-PERF-{i:03d}",
            po=po,
            received_by=stores,
            received_date=timezone.now(),
        )
        rl = ReceiptLine.objects.create(
            receipt=grn,
            po_line=po_line,
            quantity_received=Decimal("10.00"),
            quantity_accepted=Decimal("8.00"),
            quantity_rejected=Decimal("2.00"),
        )
        RejectionRecord.objects.create(
            receipt_line=rl,
            rejected_quantity=Decimal("2.00"),
            rejection_reason=f"Defect {i}",
            returned_to_vendor=(i % 2 == 0),
        )

    api = APIClient()
    api.force_authenticate(user=perf_org_setup["superadmin"])

    with CaptureQueriesContext(connection) as ctx_rej:
        res_rej = api.get("/api/v1/reports/receipt-rejection/")
    assert res_rej.status_code == 200
    assert len(res_rej.json()) == 15
    assert (
        len(ctx_rej.captured_queries) <= 10
    ), f"Receipt rejection API ran {len(ctx_rej.captured_queries)} queries (N+1 regression)"

    with CaptureQueriesContext(connection) as ctx_sum:
        res_sum = api.get("/api/v1/reports/receipt-delivery-summary/")
    assert res_sum.status_code == 200
    assert res_sum.json()["total_lines"] == 15
    assert (
        len(ctx_sum.captured_queries) <= 10
    ), f"Receipt summary API ran {len(ctx_sum.captured_queries)} queries (N+1 regression)"

    web = Client()
    web.force_login(stores)
    with CaptureQueriesContext(connection) as ctx_page:
        res_page = web.get("/reports/delivery-performance/")
    assert res_page.status_code == 200
    assert (
        len(ctx_page.captured_queries) <= 22
    ), f"Delivery performance page ran {len(ctx_page.captured_queries)} queries (double-call/N+1 regression)"


@pytest.mark.django_db
def test_perf_004_purchase_order_list_has_no_n_plus_1(perf_org_setup):
    """PO list endpoints must use prefetched relations instead of .count()/.first() per row."""
    cat = perf_org_setup["cat"]
    org = perf_org_setup["org"]
    cc = perf_org_setup["cc"]
    sa = perf_org_setup["superadmin"]
    vendor = Vendor.objects.create(
        organization=org,
        legal_name="PO Perf Vendor",
        vendor_number="VND-PO-001",
        category=cat,
        status=Vendor.STATUS_ACTIVE,
    )

    for i in range(15):
        po = PurchaseOrder.objects.create(
            po_number=f"PO-PERF-{i:03d}",
            vendor=vendor,
            cost_center=cc,
            total_amount=Decimal("500.00"),
            status=PurchaseOrder.STATUS_ISSUED,
            created_by=sa,
        )
        line = POLine.objects.create(
            po=po,
            item_description=f"Item {i}",
            quantity=Decimal("5.00"),
            unit_price=Decimal("100.00"),
        )
        DeliverySchedule.objects.create(
            po=po,
            po_line=line,
            expected_delivery_date=date.today() + timedelta(days=7),
            quantity_expected=Decimal("5.00"),
        )
        POAmendment.objects.create(
            po=po,
            amendment_number=1,
            reason=f"Amend {i}",
            delta_amount=Decimal("10.00"),
            previous_version_snapshot={"total_amount": "500.00"},
            requested_by=sa,
            approved_by=sa,
        )
        SupplierInvoice.objects.create(
            invoice_number=f"INV-PERF-{i:03d}",
            po=po,
            vendor=vendor,
            invoice_date=date.today(),
            due_date=date.today() + timedelta(days=30),
            subtotal=Decimal("500.00"),
            tax_amount=Decimal("50.00"),
            total_amount=Decimal("550.00"),
        )

    api = APIClient()
    api.force_authenticate(user=sa)

    for url in ("/api/v1/purchase-orders/", "/api/v1/orders/"):
        with CaptureQueriesContext(connection) as ctx:
            res = api.get(url)
        assert res.status_code == 200
        assert res.json()["count"] == 15
        assert (
            len(ctx.captured_queries) <= 22
        ), f"{url} executed {len(ctx.captured_queries)} queries for 15 POs (N+1 regression)"


@pytest.mark.django_db
def test_perf_005_core_list_apis_and_policies_have_no_n_plus_1(perf_org_setup):
    """Contracts, Sourcing Events, Vendors, Requisitions, and Approval Policies stay bounded in queries."""
    cat = perf_org_setup["cat"]
    org = perf_org_setup["org"]
    dept = perf_org_setup["dept"]
    cc = perf_org_setup["cc"]
    sa = perf_org_setup["superadmin"]
    req_user = perf_org_setup["requester"]

    # Approval Policy + Steps + M2M
    for i in range(6):
        pol = ApprovalPolicy.objects.create(
            name=f"Policy {i}",
            module=ApprovalPolicy.MODULE_PR,
            organization=org,
            min_amount=Decimal(i * 1000),
            is_active=True,
        )
        pol.departments.add(dept)
        pol.cost_centers.add(cc)
        ApprovalStep.objects.create(
            policy=pol,
            step_number=1,
            approver_role=perf_org_setup["app_role"],
            description="Dept Approval",
        )

    # Vendors + risk + scorecard
    vendors = []
    for i in range(12):
        v = Vendor.objects.create(
            organization=org,
            legal_name=f"List Vendor {i:03d}",
            vendor_number=f"VND-LST-{i:03d}",
            tax_identification_number=f"TIN-LST-{i:03d}",
            category=cat,
            email=f"v{i}@perf.test",
            status=Vendor.STATUS_ACTIVE,
        )
        VendorRiskRecord.objects.create(
            vendor=v, risk_level=VendorRiskRecord.RISK_LEVEL_LOW, assessed_by=sa
        )
        VendorScorecard.objects.create(
            vendor=v,
            evaluation_period="2026-Q4",
            delivery_score=Decimal("90.0"),
            quality_score=Decimal("90.0"),
            price_score=Decimal("90.0"),
            responsiveness_score=Decimal("90.0"),
            compliance_score=Decimal("90.0"),
            sla_score=Decimal("90.0"),
            evaluated_by=sa,
        )
        vendors.append(v)

    # Contracts (including TERMINATED) + versions + docs + audit log
    for i in range(10):
        c = Contract.objects.create(
            contract_number=f"CON-PERF-{i:03d}",
            title=f"Contract {i}",
            vendor=vendors[i],
            contract_owner=sa,
            contract_value=Decimal("5000.00"),
            start_date=date.today(),
            end_date=date.today() + timedelta(days=30),
            status=Contract.STATUS_TERMINATED if i % 2 == 0 else Contract.STATUS_ACTIVE,
        )
        ContractVersion.objects.create(
            contract=c,
            version_number=1,
            contract_value=Decimal("5000.00"),
            start_date=date.today(),
            end_date=date.today() + timedelta(days=30),
            amendment_summary="Initial",
            approved_by=sa,
        )
        ContractDocument.objects.create(
            contract=c,
            title="MSA.pdf",
            uploaded_by=sa,
        )
        if c.status == Contract.STATUS_TERMINATED:
            AuditLog.objects.create(
                actor=sa,
                action=AuditLog.ACTION_UPDATE,
                target_model="Contract",
                target_object_id=str(c.id),
                new_state={"status": Contract.STATUS_TERMINATED, "reason": "Expired"},
            )

    # Requisitions + Sourcing Events
    now = timezone.now()
    for i in range(12):
        pr = PurchaseRequisition.objects.create(
            pr_number=f"PR-PERF-{i:03d}",
            title=f"PR {i}",
            justification="Perf test",
            requester=req_user,
            department=dept,
            cost_center=cc,
            total_amount=Decimal(str(100 + i * 137)),
            requested_delivery_date=date.today() + timedelta(days=7),
            status=PurchaseRequisition.STATUS_SUBMITTED,
        )
        PRLine.objects.create(
            requisition=pr,
            item_description=f"PR Line {i}",
            quantity=Decimal("2.00"),
            estimated_unit_price=Decimal("50.00"),
            estimated_total=Decimal("100.00"),
        )
        ev = SourcingEvent.objects.create(
            event_number=f"RFQ-PERF-{i:03d}",
            title=f"Event {i}",
            requisition=pr,
            bid_start_date=now - timedelta(days=1),
            bid_end_date=now + timedelta(days=5),
            status=SourcingEvent.STATUS_BID_WINDOW,
            created_by=sa,
        )
        BidInvite.objects.create(event=ev, vendor=vendors[i % len(vendors)])
        VendorBid.objects.create(
            event=ev,
            vendor=vendors[i % len(vendors)],
            bid_number=f"BID-PERF-{i:03d}",
            total_bid_amount=Decimal("400.00"),
            status=VendorBid.STATUS_SUBMITTED,
        )
        AuditLog.objects.create(
            actor=sa,
            action="PUBLISH",
            target_model="SourcingEvent",
            target_object_id=str(ev.id),
            new_state={"status": "BID_WINDOW"},
        )

    api = APIClient()
    api.force_authenticate(user=sa)

    checks = [
        ("/api/v1/contracts/", 22),
        ("/api/v1/sourcing/events/", 20),
        ("/api/v1/vendors/", 24),
        ("/api/v1/requisitions/", 24),
        ("/api/v1/approvals/policies/", 14),
        ("/api/v1/reports/sourcing-cycle/", 12),
        ("/api/v1/reports/dashboard-summary/", 20),
    ]
    for url, max_queries in checks:
        with CaptureQueriesContext(connection) as ctx:
            res = api.get(url)
        assert res.status_code == 200, f"{url} returned {res.status_code}"
        assert (
            len(ctx.captured_queries) <= max_queries
        ), f"{url} executed {len(ctx.captured_queries)} queries (limit {max_queries})"


@pytest.mark.django_db
def test_perf_006_approvals_inbox_queries_bounded(perf_org_setup):
    """Approvals inbox page must batch policy/action/approver checks across the 10-item page."""
    dept = perf_org_setup["dept"]
    cc = perf_org_setup["cc"]
    org = perf_org_setup["org"]
    req_user = perf_org_setup["requester"]
    approver = perf_org_setup["approver"]

    pol = ApprovalPolicy.objects.create(
        name="Inbox PR Policy",
        module=ApprovalPolicy.MODULE_PR,
        organization=org,
        min_amount=Decimal("0.00"),
        is_active=True,
    )
    ApprovalStep.objects.create(
        policy=pol,
        step_number=1,
        approver_role=perf_org_setup["app_role"],
        description="Dept Approval",
    )

    for i in range(12):
        pr = PurchaseRequisition.objects.create(
            pr_number=f"PR-INB-{i:03d}",
            title=f"Inbox PR {i}",
            justification="Need",
            requester=req_user,
            department=dept,
            cost_center=cc,
            total_amount=Decimal(str(200 + i * 50)),
            requested_delivery_date=date.today() + timedelta(days=7),
            status=PurchaseRequisition.STATUS_SUBMITTED,
        )
        ApprovalAction.objects.create(
            actor=req_user,
            action=ApprovalAction.ACTION_SUBMIT,
            target_model_name="PurchaseRequisition",
            target_object_id=str(pr.id),
        )

    client = Client()
    client.force_login(approver)
    with CaptureQueriesContext(connection) as ctx:
        res = client.get("/approvals/inbox/")
    assert res.status_code == 200
    assert (
        len(ctx.captured_queries) <= 32
    ), f"/approvals/inbox/ ran {len(ctx.captured_queries)} queries for 12 pending PRs (N+1 regression)"


@pytest.mark.django_db
def test_perf_n01_api_health_signed_in_executes_zero_auth_or_session_queries(perf_org_setup):
    """Signed-in requests to /api/v1/health/ must skip session/user DB queries just like /health."""
    client = Client()
    client.force_login(perf_org_setup["requester"])

    with CaptureQueriesContext(connection) as ctx:
        resp = client.get("/api/v1/health/")
    assert resp.status_code == 200
    assert (
        len(ctx.captured_queries) <= 1
    ), f"Signed-in /api/v1/health/ executed {len(ctx.captured_queries)} DB queries: {ctx.captured_queries}"


@pytest.mark.django_db
def test_perf_n01_cached_model_backend_preloads_user_relations(perf_org_setup):
    """CachedModelBackend.get_user must preload role/org/dept/cost_center/vendor in 1 query."""
    from apps.accounts.backends import CachedModelBackend

    backend = CachedModelBackend()
    req = perf_org_setup["requester"]
    with CaptureQueriesContext(connection) as ctx:
        loaded = backend.get_user(req.pk)
        assert loaded is not None
        assert loaded.role_code == Role.REQUESTER
        assert loaded.effective_organization == perf_org_setup["org"]
    assert (
        len(ctx.captured_queries) == 1
    ), f"CachedModelBackend.get_user ran {len(ctx.captured_queries)} queries, expected 1"


@pytest.mark.django_db
def test_perf_n01_throttled_session_backend_avoids_redundant_db_writes():
    """ThrottledCachedDBSessionStore must write to DB on create/critical keys, and skip DB on sliding _last_activity_ts."""
    import time

    from apps.core.session_backend import SessionStore

    store = SessionStore()
    store["_auth_user_id"] = "123"
    store["_last_activity_ts"] = time.time()
    store.save(must_create=True)

    # Reload and update only _last_activity_ts within 60s -> 0 DB queries on save()
    reloaded = SessionStore(session_key=store.session_key)
    reloaded["_last_activity_ts"] = time.time()
    with CaptureQueriesContext(connection) as ctx:
        reloaded.save(must_create=False)
    assert (
        len(ctx.captured_queries) == 0
    ), f"Sliding _last_activity_ts save ran {len(ctx.captured_queries)} DB queries, expected 0"

    # Updating a non-sliding key must sync to DB
    reloaded["_just_logged_in"] = True
    with CaptureQueriesContext(connection) as ctx_crit:
        reloaded.save(must_create=False)
    assert len(ctx_crit.captured_queries) >= 1


@pytest.mark.django_db
def test_perf_n02_manager_spend_summary_and_budget_exceptions_no_n_plus_1(perf_org_setup):
    """ManagerSpendSummaryAPIView and ManagerBudgetExceptionsAPIView must stay O(1) in query count."""
    org = perf_org_setup["org"]
    dept = perf_org_setup["dept"]
    cc = perf_org_setup["cc"]
    req_user = perf_org_setup["requester"]
    sa = perf_org_setup["superadmin"]

    for i in range(6):
        PurchaseRequisition.objects.create(
            pr_number=f"PR-EXC-{i:03d}",
            title=f"Budget Review PR {i}",
            justification="Overrun",
            requester=req_user,
            department=dept,
            cost_center=cc,
            total_amount=Decimal(str(5000 + i * 100)),
            requested_delivery_date=date.today() + timedelta(days=7),
            status=PurchaseRequisition.STATUS_BUDGET_REVIEW,
        )

    client = APIClient()
    client.force_authenticate(user=sa)

    with CaptureQueriesContext(connection) as ctx_spend:
        resp_spend = client.get("/api/v1/manager/spend/summary/")
    assert resp_spend.status_code == 200
    assert (
        len(ctx_spend.captured_queries) <= 4
    ), f"/api/v1/manager/spend/summary/ ran {len(ctx_spend.captured_queries)} queries"

    with CaptureQueriesContext(connection) as ctx_exc:
        resp_exc = client.get("/api/v1/manager/budget-exceptions/")
    assert resp_exc.status_code == 200
    assert (
        len(ctx_exc.captured_queries) <= 12
    ), f"/api/v1/manager/budget-exceptions/ ran {len(ctx_exc.captured_queries)} queries for 6 overrun PRs (N+1)"

