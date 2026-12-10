import datetime
from decimal import Decimal

import pytest
from django.core.management import call_command
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.approvals.models import ApprovalAction, ApprovalPolicy, ApprovalStep
from apps.budgets.models import Budget
from apps.orders.models import POLine, PurchaseOrder
from apps.organization.models import CostCenter, Department, FiscalPeriod, Organization
from apps.requisitions.models import PRLine, PurchaseRequisition
from apps.requisitions.services import submit_purchase_requisition_service
from apps.vendors.models import Vendor, VendorCategory


@pytest.fixture
def two_step_pr_env(db):
    org = Organization.objects.create(name="Regression Org", code="REG-ORG")
    dept = Department.objects.create(organization=org, name="IT", code="IT-REG")
    cc = CostCenter.objects.create(department=dept, name="IT CC", code="CC-IT-REG")
    today = timezone.now().date()
    fp = FiscalPeriod.objects.create(
        organization=org,
        year=today.year,
        period_number=1,
        name=f"FY{today.year}-REG",
        start_date=today - datetime.timedelta(days=10),
        end_date=today + datetime.timedelta(days=180),
        is_closed=False,
    )
    Budget.objects.create(
        cost_center=cc,
        fiscal_period=fp,
        allocated_amount=Decimal("100000.00"),
        allow_overspend=False,
    )

    roles = {}
    for code in [
        Role.REQUESTER,
        Role.DEPT_APPROVER,
        Role.PROC_MGR,
        Role.PROC_EXEC,
        Role.FINANCE_AP,
        Role.LEGAL_MGR,
        Role.STORES_RECEIVER,
    ]:
        roles[code], _ = Role.objects.get_or_create(code=code, defaults={"name": code})

    req_user = User.objects.create_user(
        email="reg.req@test.local",
        password="Password123!",
        role=roles[Role.REQUESTER],
        organization=org,
        department=dept,
        cost_center=cc,
    )
    dept_appr = User.objects.create_user(
        email="reg.appr@test.local",
        password="Password123!",
        role=roles[Role.DEPT_APPROVER],
        organization=org,
        department=dept,
    )
    proc_mgr = User.objects.create_user(
        email="reg.procmgr@test.local",
        password="Password123!",
        role=roles[Role.PROC_MGR],
        organization=org,
    )
    proc_exec = User.objects.create_user(
        email="reg.procexec@test.local",
        password="Password123!",
        role=roles[Role.PROC_EXEC],
        organization=org,
    )
    legal_mgr = User.objects.create_user(
        email="reg.legal@test.local",
        password="Password123!",
        role=roles[Role.LEGAL_MGR],
        organization=org,
    )
    receiver = User.objects.create_user(
        email="reg.recv@test.local",
        password="Password123!",
        role=roles[Role.STORES_RECEIVER],
        organization=org,
    )

    ApprovalPolicy.objects.filter(module=ApprovalPolicy.MODULE_PR).delete()
    policy = ApprovalPolicy.objects.create(
        name="Two-Step Regression PR Policy",
        organization=org,
        department=dept,
        module=ApprovalPolicy.MODULE_PR,
        min_amount=Decimal("0.00"),
        is_active=True,
    )
    ApprovalStep.objects.create(
        policy=policy, step_number=1, approver_role=roles[Role.DEPT_APPROVER]
    )
    ApprovalStep.objects.create(policy=policy, step_number=2, approver_role=roles[Role.PROC_MGR])

    return {
        "org": org,
        "dept": dept,
        "cc": cc,
        "req_user": req_user,
        "dept_appr": dept_appr,
        "proc_mgr": proc_mgr,
        "proc_exec": proc_exec,
        "legal_mgr": legal_mgr,
        "receiver": receiver,
    }


@pytest.mark.django_db
def test_obs_001_crud_012_two_step_pr_step2_proc_mgr_ui_and_desk(two_step_pr_env):
    """OBS-001 / CRUD-012: After Step-1 Dept Approver approves, Step-2 PROC_MGR can approve PR to APPROVED."""
    env = two_step_pr_env
    pr = PurchaseRequisition.objects.create(
        pr_number="PR-REG-STEP2-01",
        title="Two-Step Server Upgrade",
        justification="Production upgrade",
        requester=env["req_user"],
        department=env["dept"],
        cost_center=env["cc"],
        status=PurchaseRequisition.STATUS_DRAFT,
        total_amount=Decimal("500.00"),
        requested_delivery_date=timezone.now().date() + datetime.timedelta(days=10),
    )
    PRLine.objects.create(
        requisition=pr,
        item_description="SSD Module",
        quantity=Decimal("2"),
        unit_of_measure="EA",
        estimated_unit_price=Decimal("250.00"),
    )
    submit_purchase_requisition_service(requisition=pr, user=env["req_user"])

    # Step 1 pending: PROC_MGR must NOT see Approve PR yet
    mgr_client = Client()
    mgr_client.force_login(env["proc_mgr"])
    pre_detail = mgr_client.get(f"/requisitions/{pr.id}/")
    assert pre_detail.status_code == 200
    assert pre_detail.context["can_approve"] is False
    desk_before = mgr_client.get("/api/v1/manager/approvals/").json()
    pr_row_before = next(
        it for it in desk_before["results"] if it["reference_number"] == pr.pr_number
    )
    assert pr_row_before["can_approve"] is False

    # Step 1 approved by Dept Approver
    appr_client = Client()
    appr_client.force_login(env["dept_appr"])
    step1_resp = appr_client.post(
        f"/requisitions/{pr.id}/approve/", {"comments": "Step 1 approved"}, follow=True
    )
    assert step1_resp.status_code == 200
    pr.refresh_from_db()
    assert pr.status == PurchaseRequisition.STATUS_MANAGER_REVIEW

    # Now Step 2 pending: PROC_MGR sees Approve button in /requisitions/<id>/ and Manager Desk API
    detail_step2 = mgr_client.get(f"/requisitions/{pr.id}/")
    assert detail_step2.status_code == 200
    assert detail_step2.context["can_approve"] is True
    assert "Approve PR" in detail_step2.content.decode()

    desk_step2 = mgr_client.get("/api/v1/manager/approvals/").json()
    pr_row_step2 = next(
        it for it in desk_step2["results"] if it["reference_number"] == pr.pr_number
    )
    assert pr_row_step2["can_approve"] is True

    # PROC_MGR approves Step 2 via UI view -> transitions to APPROVED
    step2_resp = mgr_client.post(
        f"/requisitions/{pr.id}/approve/", {"comments": "Step 2 Proc Mgr approved"}, follow=True
    )
    assert step2_resp.status_code == 200
    pr.refresh_from_db()
    assert pr.status == PurchaseRequisition.STATUS_APPROVED
    assert (
        ApprovalAction.objects.filter(
            target_object_id=pr.id, action=ApprovalAction.ACTION_APPROVE
        ).count()
        == 2
    )


@pytest.mark.django_db
def test_err_obs_01_manager_approval_action_returns_405_for_get(two_step_pr_env):
    """ERR-OBS-01 / ERR-004: Unsupported GET on /api/v1/manager/approvals/action/ returns 405 JSON."""
    anon = APIClient()
    assert anon.get("/api/v1/manager/approvals/action/").status_code == status.HTTP_403_FORBIDDEN

    for user_key in ["req_user", "proc_mgr"]:
        api = APIClient()
        api.force_authenticate(user=two_step_pr_env[user_key])
        res = api.get("/api/v1/manager/approvals/action/")
        assert res.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
        assert res.json()["error"]["code"] == "METHOD_NOT_ALLOWED"

    # POST by non-manager remains 403 FORBIDDEN
    req_api = APIClient()
    req_api.force_authenticate(user=two_step_pr_env["req_user"])
    res_post = req_api.post("/api/v1/manager/approvals/action/", {}, format="json")
    assert res_post.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db
def test_val_obs_01_02_create_forms_render_descriptive_validation_errors(two_step_pr_env):
    """VAL-OBS-01 & VAL-OBS-02: Vendor, Contract, Sourcing, and GRN create forms render clear validation errors."""
    env = two_step_pr_env

    # 1. Vendor create: inline format guidance + descriptive empty submit error
    exec_client = Client()
    exec_client.force_login(env["proc_exec"])
    v_get = exec_client.get(reverse("vendor_create"))
    assert v_get.status_code == 200
    v_get_html = v_get.content.decode()
    assert "novalidate" in v_get_html
    assert "TAX-12345678" in v_get_html
    assert "ABCDE1234F" in v_get_html

    v_empty = exec_client.post(reverse("vendor_create"), {})
    assert v_empty.status_code == 200
    v_empty_html = v_empty.content.decode()
    assert "Please correct the highlighted errors before submitting." in v_empty_html
    assert "invalid-feedback d-block" in v_empty_html

    # 2. Contract create: novalidate + top summary + descriptive per-field errors
    legal_client = Client()
    legal_client.force_login(env["legal_mgr"])
    c_get = legal_client.get(reverse("contract_create"))
    assert c_get.status_code == 200
    assert "novalidate" in c_get.content.decode()

    c_empty = legal_client.post(reverse("contract_create"), {})
    assert c_empty.status_code == 200
    c_empty_html = c_empty.content.decode()
    assert "Please correct the highlighted errors before submitting." in c_empty_html
    assert "invalid-feedback d-block" in c_empty_html
    assert "is-invalid" in c_empty_html

    # 3. Sourcing create: empty + inverted deadline + bad weights render descriptive errors
    now = timezone.localtime()
    s_bad = exec_client.post(
        reverse("sourcing_create"),
        {
            "title": "Bad Sourcing",
            "event_type": "RFQ",
            "bid_start_date": (now + datetime.timedelta(days=5)).strftime("%Y-%m-%dT%H:%M"),
            "bid_end_date": (now + datetime.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
            "description": "Scope description",
            "technical_weight": "60",
            "commercial_weight": "30",
        },
    )
    assert s_bad.status_code == 200
    s_bad_html = s_bad.content.decode()
    assert "Please correct the highlighted errors before submitting." in s_bad_html
    assert "Bid deadline must be after the bid start." in s_bad_html
    assert "Technical and commercial weights must total 100." in s_bad_html
    assert "invalid-feedback d-block" in s_bad_html

    # 4. GRN create: novalidate + accepted > received renders descriptive error message
    cat = VendorCategory.objects.create(name="HW", code="HW-GRN")
    vendor = Vendor.objects.create(
        legal_name="Acme Supplies Ltd",
        vendor_number="VND-GRN-01",
        tax_identification_number="TAX-GRN-001",
        category=cat,
        organization=env["org"],
        status=Vendor.STATUS_ACTIVE,
    )
    po = PurchaseOrder.objects.create(
        po_number="PO-GRN-VAL-01",
        vendor=vendor,
        cost_center=env["cc"],
        status=PurchaseOrder.STATUS_ISSUED,
        total_amount=Decimal("200.00"),
    )
    line = POLine.objects.create(
        po=po,
        item_description="Switch",
        quantity=Decimal("2"),
        unit_price=Decimal("100.00"),
    )
    recv_client = Client()
    recv_client.force_login(env["receiver"])
    grn_get = recv_client.get(reverse("receipt_create", args=[po.id]))
    assert grn_get.status_code == 200
    assert "novalidate" in grn_get.content.decode()

    grn_bad = recv_client.post(
        reverse("receipt_create", args=[po.id]),
        {
            "delivery_note_number": "DN-TEST-01",
            f"quantity_received_{line.id}": "1",
            f"quantity_accepted_{line.id}": "5",
        },
    )
    assert grn_bad.status_code == 200
    assert "exceed" in grn_bad.content.decode().lower()


@pytest.mark.django_db
def test_seed_demo_data_superadmin_matches_legal_and_procexec_visibility():
    """TC_CON_092 / TC_SRC_223: admin@hpe.com sees seeded Contracts and Sourcing Events."""
    call_command("seed_demo_data")
    admin_hpe = User.objects.get(email="admin@hpe.com")
    legal_hpe = User.objects.get(email="legal@hpe.com")
    procexec_hpe = User.objects.get(email="procexec@hpe.com")

    assert legal_hpe.organization_id == admin_hpe.organization_id
    assert procexec_hpe.organization_id == admin_hpe.organization_id

    admin_api = APIClient()
    admin_api.force_authenticate(user=admin_hpe)
    legal_api = APIClient()
    legal_api.force_authenticate(user=legal_hpe)
    exec_api = APIClient()
    exec_api.force_authenticate(user=procexec_hpe)

    c_admin = admin_api.get("/api/v1/contracts/").json()["count"]
    c_legal = legal_api.get("/api/v1/contracts/").json()["count"]
    assert c_admin > 0 and c_admin == c_legal

    s_admin = admin_api.get("/api/v1/sourcing/events/").json()["count"]
    s_exec = exec_api.get("/api/v1/sourcing/events/").json()["count"]
    assert s_admin > 0 and s_admin == s_exec


@pytest.mark.django_db
def test_err_001_002_plt_021_debug_true_still_renders_branded_404_and_auth_010_plt_035(
    two_step_pr_env,
):
    """ERR-001/002 & DEF-001/002/004: Debug-safe 404 HTML, list login payload -> 400, sanitized schema."""
    client = Client()
    client.force_login(two_step_pr_env["req_user"])
    with override_settings(DEBUG=True):
        for url in [
            "/qareg-missing-page-404/",
            "/requisitions/not-a-uuid/",
            "/requisitions/00000000-0000-0000-0000-000000000000/",
        ]:
            resp = client.get(url)
            assert resp.status_code == 404
            body = resp.content.decode()
            assert "DEBUG = True" not in body
            assert "URLconf" not in body

    api = APIClient()
    login_list_resp = api.post("/api/v1/auth/login/", [], format="json")
    assert login_list_resp.status_code == status.HTTP_400_BAD_REQUEST

    schema_resp = api.get("/api/schema/?format=json")
    assert schema_resp.status_code == status.HTTP_200_OK
    schema_text = schema_resp.content.decode()
    assert "placeholder_password_only" in schema_text
    assert "Password123!" not in schema_text
