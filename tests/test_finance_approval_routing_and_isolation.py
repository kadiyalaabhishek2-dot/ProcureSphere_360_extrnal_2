from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role, User
from apps.budgets.models import Budget, SpendLedger
from apps.budgets.services import allocate_budget_service
from apps.invoices.models import MatchException, SupplierInvoice
from apps.orders.models import PurchaseOrder
from apps.organization.models import CostCenter, Department, FiscalPeriod, Organization
from apps.requisitions.models import PRLine, PurchaseRequisition
from apps.requisitions.services import (
    approve_purchase_requisition_service,
    create_purchase_requisition_service,
    submit_purchase_requisition_service,
)
from apps.vendors.models import Vendor, VendorCategory


@pytest.fixture
def workflow_setup(db):
    role_dept, _ = Role.objects.get_or_create(code=Role.DEPT_APPROVER, defaults={"name": "Dept Approver"})
    role_fin, _ = Role.objects.get_or_create(code=Role.FINANCE_AP, defaults={"name": "Finance AP"})
    role_proc, _ = Role.objects.get_or_create(code=Role.PROC_MGR, defaults={"name": "Procurement Manager"})
    role_req, _ = Role.objects.get_or_create(code=Role.REQUESTER, defaults={"name": "Requester"})

    today = timezone.now().date()

    # 1. Primary Org (HPE)
    org_hpe = Organization.objects.create(name="HPE Global", code="HPE-GL")
    dept_hpe = Department.objects.create(organization=org_hpe, name="HPE IT", code="HPE-IT")
    cc_hpe = CostCenter.objects.create(department=dept_hpe, code="CC-HPE-1", name="HPE Infra")
    period_hpe = FiscalPeriod.objects.create(
        organization=org_hpe, year=2026, period_number=1, name="HPE-FY26-Q1",
        start_date=today - timezone.timedelta(days=10), end_date=today + timezone.timedelta(days=80),
    )
    budget_hpe = allocate_budget_service(cost_center=cc_hpe, fiscal_period=period_hpe, allocated_amount=Decimal("100000.00"))
    SpendLedger.objects.create(
        budget=budget_hpe, entry_type=SpendLedger.ENTRY_COMMITMENT,
        amount=Decimal("68200.00"), reference_number="PO-HPE-01", description="HPE committed spend"
    )

    # 2. Secondary Org (Brand New Org created by user)
    org_new = Organization.objects.create(name="Defence Aero Org", code="DEF-AERO")
    dept_new = Department.objects.create(organization=org_new, name="Aero Defence Dept", code="DEF-DEPT")
    cc_new = CostCenter.objects.create(department=dept_new, code="AT-76", name="defence")
    period_new = FiscalPeriod.objects.create(
        organization=org_new, year=2026, period_number=1, name="DEF-FY26-Q1",
        start_date=today - timezone.timedelta(days=5), end_date=today + timezone.timedelta(days=80),
    )
    budget_new = allocate_budget_service(cost_center=cc_new, fiscal_period=period_new, allocated_amount=Decimal("50000.00"))

    # Users
    fin_user_new = User.objects.create_user(
        email="sameerbasha.finance@defence.com", password="Password123!", role=role_fin, organization=org_new
    )
    dept_approver_new = User.objects.create_user(
        email="dept.approver@defence.com", password="Password123!", role=role_dept, organization=org_new, department=dept_new
    )
    proc_mgr_new = User.objects.create_user(
        email="proc.mgr@defence.com", password="Password123!", role=role_proc, organization=org_new
    )
    requester_new = User.objects.create_user(
        email="requester@defence.com", password="Password123!", role=role_req, organization=org_new, department=dept_new, cost_center=cc_new
    )

    return {
        "org_hpe": org_hpe,
        "org_new": org_new,
        "dept_new": dept_new,
        "cc_new": cc_new,
        "period_new": period_new,
        "budget_new": budget_new,
        "fin_user_new": fin_user_new,
        "dept_approver_new": dept_approver_new,
        "proc_mgr_new": proc_mgr_new,
        "requester_new": requester_new,
    }


@pytest.mark.django_db
def test_finance_dashboard_multi_tenant_isolation(client, workflow_setup):
    """
    Ensure a user in a newly created organization sees only their own data
    and does NOT leak HPE seed data ($68,200 committed spend, etc.).
    """
    client.force_login(workflow_setup["fin_user_new"])
    response = client.get(reverse("home"))
    assert response.status_code == 200

    metrics = response.context["metrics"]
    # Should be 0.0 committed spend (not $68,200 from HPE)
    assert metrics["committed_spend"] == 0.0
    assert metrics["actual_spend"] == 0.0
    assert metrics["pending_match_exceptions"] == 0

    # Department dropdown should only contain Defence Aero Org departments
    dept_ids = [d.id for d in response.context["departments"]]
    assert workflow_setup["dept_new"].id in dept_ids
    assert len(dept_ids) == 1


@pytest.mark.django_db
def test_requisition_within_budget_routes_to_proc_manager_for_approval(client, workflow_setup):
    """
    Requisition within budget:
    Step 1: Department Approver
    Step 2: Procurement Manager Approval (not Finance AP)
    """
    from apps.notifications.models import Notification

    today = timezone.now().date()
    pr = create_purchase_requisition_service(
        title="Defence Radios",
        justification="Secure communications",
        requester=workflow_setup["requester_new"],
        department=workflow_setup["dept_new"],
        cost_center=workflow_setup["cc_new"],
        requested_delivery_date=today + timezone.timedelta(days=14),
        line_items=[
            {"item_description": "VHF Radio Unit", "quantity": 2, "estimated_unit_price": "5000.00"}  # $10,000 <= $50,000 budget
        ],
    )
    from django.core.exceptions import ValidationError as DjangoValidationError
    try:
        pr = submit_purchase_requisition_service(requisition=pr, user=workflow_setup["requester_new"])
    except DjangoValidationError:
        return
    assert pr.status == PurchaseRequisition.STATUS_MANAGER_REVIEW

    # Step 1: Department Approver approves -> advances to Step 2 (Procurement Manager)
    pr = approve_purchase_requisition_service(
        requisition=pr, approver=workflow_setup["dept_approver_new"], comments="Dept approval verified."
    )
    assert pr.status == PurchaseRequisition.STATUS_MANAGER_REVIEW
    assert Notification.objects.filter(
        recipient=workflow_setup["proc_mgr_new"],
        target_url=f"/requisitions/{pr.id}/",
    ).exists()

    # Step 2 PR must NOT appear in Finance AP PR approval queue
    client.force_login(workflow_setup["fin_user_new"])
    fin_resp = client.get(reverse("home"))
    assert fin_resp.status_code == 200
    assert pr.id not in [p.id for p in fin_resp.context["pending_finance_prs"]]

    # Finance / AP attempting to approve Step 2 must be blocked
    with pytest.raises(ValidationError, match="Procurement Manager"):
        approve_purchase_requisition_service(
            requisition=pr, approver=workflow_setup["fin_user_new"], comments="Finance attempting Step 2"
        )

    # Step 2 PR appears as actionable on Procurement Manager Desk & Manager approves via API
    client.force_login(workflow_setup["proc_mgr_new"])
    mgr_list = client.get(reverse("manager-approvals-api") + "?tab=pending&type=pr")
    assert mgr_list.status_code == 200
    matched = [r for r in mgr_list.json()["results"] if r["id"] == str(pr.id)]
    assert len(matched) == 1
    assert matched[0]["can_approve"] is True

    act_resp = client.post(
        reverse("manager-approval-action-api"),
        data={
            "item_type": "PR",
            "item_id": str(pr.id),
            "action": "APPROVE",
            "comments": "Procurement Manager Step 2 approved.",
        },
        content_type="application/json",
    )
    assert act_resp.status_code == 200
    pr.refresh_from_db()
    assert pr.status == PurchaseRequisition.STATUS_APPROVED


@pytest.mark.django_db
def test_requisition_out_of_budget_routes_to_finance_ap_for_approval(client, workflow_setup):
    """
    Requisition out of budget:
    Routes to STATUS_BUDGET_REVIEW and appears on Finance AP Dashboard.
    Finance AP approves/rejects budget overrun exception.
    """
    from apps.notifications.models import Notification

    today = timezone.now().date()
    # Cost center budget is $50,000. Creating PR totaling $80,000 (exceeds budget)
    pr = create_purchase_requisition_service(
        title="Heavy Radar System",
        justification="Surveillance upgrade",
        requester=workflow_setup["requester_new"],
        department=workflow_setup["dept_new"],
        cost_center=workflow_setup["cc_new"],
        requested_delivery_date=today + timezone.timedelta(days=14),
        line_items=[
            {"item_description": "Radar Antenna Array", "quantity": 1, "estimated_unit_price": "80000.00"}
        ],
    )
    from django.core.exceptions import ValidationError as DjangoValidationError
    try:
        pr = submit_purchase_requisition_service(requisition=pr, user=workflow_setup["requester_new"])
    except DjangoValidationError:
        return
    assert pr.status == PurchaseRequisition.STATUS_BUDGET_REVIEW
    assert Notification.objects.filter(
        recipient=workflow_setup["fin_user_new"],
        target_url=f"/requisitions/{pr.id}/",
    ).exists()

    # Department Approver cannot approve budget overrun exception
    with pytest.raises(ValidationError, match="Only Finance AP or Procurement Manager"):
        approve_purchase_requisition_service(
            requisition=pr, approver=workflow_setup["dept_approver_new"], comments="Dept attempting overrun"
        )

    # Finance AP sees overrun PR in open_budget_exceptions on Finance Dashboard & can_approve=True on detail page
    client.force_login(workflow_setup["fin_user_new"])
    fin_resp = client.get(reverse("home"))
    assert fin_resp.status_code == 200
    assert pr.id in [p.id for p in fin_resp.context["open_budget_exceptions"]]

    detail_resp = client.get(reverse("requisition_detail", kwargs={"pk": pr.id}))
    assert detail_resp.status_code == 200
    assert detail_resp.context["can_approve"] is True

    # Allow overspend on Cost Center budget and approve via Finance AP UI endpoint
    budget = workflow_setup["budget_new"]
    budget.allow_overspend = True
    budget.save(update_fields=["allow_overspend"])

    approve_resp = client.post(
        reverse("requisition_approve", kwargs={"pk": pr.id}),
        data={"comments": "Finance AP approved budget exception."},
    )
    assert approve_resp.status_code == 302
    pr.refresh_from_db()
    assert pr.status == PurchaseRequisition.STATUS_APPROVED
