import os
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from apps.accounts.models import Role, User
from apps.approvals.models import ApprovalAction
from apps.approvals.services import process_approval_action_service
from apps.budgets.models import Budget
from apps.budgets.services import validate_budget_availability_service
from apps.core.validators import validate_pr_attachment
from apps.organization.models import CostCenter, Department
from apps.requisitions.models import PRAttachment, PRLine, PurchaseRequisition
from apps.requisitions.services import (
    create_purchase_requisition_service,
    submit_purchase_requisition_service,
)


def _resolve_requisition_layout(user, role_code):
    """
    Resolve base layout template for requisition views based on the authenticated user and role.
    Super Admin and Admins render in layouts/superadmin_base.html so they remain inside the Admin workspace.
    """
    if getattr(user, "is_superuser", False) or role_code in [
        Role.SUPER_ADMIN,
        "SUPER_ADMIN",
        "ADMIN",
    ]:
        return "layouts/superadmin_base.html"
    if role_code in [Role.PROC_MGR, "PROC_MGR"]:
        return "manager/base_manager.html"
    if role_code in [Role.AUDITOR, "AUDITOR"]:
        return "audit/base_auditor.html"
    if role_code in [Role.LEGAL_MGR, "LEGAL_MGR"]:
        return "layouts/legal_base.html"
    if role_code in [Role.DEPT_APPROVER, Role.PROC_EXEC, "DEPT_APPROVER", "PROC_EXEC"]:
        return "layouts/approver_base.html"
    if role_code in [Role.FINANCE_AP, "FINANCE_AP"]:
        return "layouts/finance_base.html"
    if role_code in [Role.STORES_RECEIVER, "STORES_RECEIVER"]:
        return "layouts/stores_base.html"
    return "layouts/requester_base.html"


@login_required(login_url="/login/")
def list_view(request):
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else Role.SUPER_ADMIN
    )
    if not user.is_superuser and (
        getattr(user, "is_vendor", False)
        or role_code in [Role.VENDOR_USER, Role.STORES_RECEIVER, Role.LEGAL_MGR]
    ):
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied("Access to Purchase Requisitions is restricted for your role.")
    search_q = request.GET.get("q", "").strip()
    status_filter = request.GET.get("status", "").strip()

    if role_code == Role.REQUESTER:
        if user.department_id:
            items = (
                PurchaseRequisition.objects.filter(
                    Q(requester=user)
                    | Q(department_id=user.department_id)
                    | Q(cost_center__department_id=user.department_id)
                )
                .distinct()
                .order_by("-created_at")
            )
        else:
            items = PurchaseRequisition.objects.filter(requester=user).order_by("-created_at")
    elif role_code == Role.DEPT_APPROVER:
        user_department = getattr(user, "department", None)
        if not user_department:
            managed_cc = (
                CostCenter.objects.filter(manager=user).select_related("department").first()
            )
            if managed_cc and managed_cc.department:
                user_department = managed_cc.department
            elif getattr(user, "organization", None):
                user_department = Department.objects.filter(organization=user.organization).first()

        user_org = getattr(user, "organization", None) or (
            user_department.organization if user_department else None
        )
        if user_department:
            depts_with_approvers = Department.objects.filter(
                organization=user_org,
                users__role__code=Role.DEPT_APPROVER,
                users__is_active=True,
            ).exclude(id=user_department.id)

            items = (
                PurchaseRequisition.objects.filter(
                    Q(department=user_department)
                    | Q(cost_center__manager=user)
                    | (
                        Q(department__organization=user_org)
                        & ~Q(department__in=depts_with_approvers)
                    )
                )
                .exclude(status=PurchaseRequisition.STATUS_DRAFT)
                .distinct()
                .order_by("-created_at")
            )
        elif user_org:
            items = (
                PurchaseRequisition.objects.filter(
                    Q(department__organization=user_org) | Q(cost_center__manager=user)
                )
                .exclude(status=PurchaseRequisition.STATUS_DRAFT)
                .distinct()
                .order_by("-created_at")
            )
        else:
            items = PurchaseRequisition.objects.none().order_by("-created_at")
    elif role_code == Role.FINANCE_AP:
        user_org = getattr(user, "effective_organization", None) or getattr(
            user, "organization", None
        )
        if user_org:
            items = (
                PurchaseRequisition.objects.filter(
                    Q(department__organization=user_org)
                    | Q(cost_center__department__organization=user_org)
                    | Q(requester__organization=user_org)
                )
                .distinct()
                .order_by("-created_at")
            )
        else:
            items = PurchaseRequisition.objects.none().order_by("-created_at")
    elif role_code in [Role.PROC_EXEC, Role.PROC_MGR, Role.SUPER_ADMIN, Role.AUDITOR]:
        items = PurchaseRequisition.objects.all().order_by("-created_at")
    else:
        items = PurchaseRequisition.objects.none().order_by("-created_at")

    # Enforce multi-tenant organization boundary across all roles
    user_org = getattr(user, "effective_organization", None) or getattr(user, "organization", None)
    if user_org and not (getattr(user, "is_superuser", False) and not user.organization_id):
        items = items.filter(
            Q(department__organization=user_org)
            | Q(cost_center__department__organization=user_org)
            | Q(requester__organization=user_org)
        ).distinct()

    if search_q:
        items = items.filter(
            Q(pr_number__icontains=search_q)
            | Q(title__icontains=search_q)
            | Q(requester__email__icontains=search_q)
        )

    if status_filter:
        if status_filter == "PENDING":
            items = items.filter(
                status__in=[
                    PurchaseRequisition.STATUS_SUBMITTED,
                    PurchaseRequisition.STATUS_MANAGER_REVIEW,
                    PurchaseRequisition.STATUS_BUDGET_REVIEW,
                ]
            )
        elif status_filter == "APPROVED":
            items = items.filter(
                status__in=[
                    PurchaseRequisition.STATUS_APPROVED,
                    PurchaseRequisition.STATUS_SOURCING,
                    PurchaseRequisition.STATUS_PO_ISSUED,
                ]
            )
        else:
            items = items.filter(status=status_filter)

    items = items.select_related("requester", "department").prefetch_related(
        "purchase_orders", "sourcing_events"
    )

    # Pagination (10 items per page)
    paginator = Paginator(items, 10)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    query_params = request.GET.copy()
    if "page" in query_params:
        query_params.pop("page")
    querystring = query_params.urlencode()

    base_layout = _resolve_requisition_layout(user, role_code)

    return render(
        request,
        "pages/requisitions/list.html",
        {
            "items": page_obj,
            "page_obj": page_obj,
            "querystring": querystring,
            "role_code": role_code,
            "base_layout": base_layout,
            "active_nav": "dept_prs" if role_code == Role.DEPT_APPROVER else "my_prs",
            "search_q": search_q,
            "status_filter": status_filter,
        },
    )


@login_required(login_url="/login/")
def create_view(request):
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else Role.SUPER_ADMIN
    )
    if role_code not in [Role.REQUESTER, Role.SUPER_ADMIN]:
        messages.error(
            request,
            f"Permission Denied: Only Requesters hold permissions to create purchase requisitions (current role: {role_code}).",
        )
        if role_code == Role.PROC_MGR:
            return redirect("/manager/pipeline/")
        if role_code == Role.AUDITOR:
            return redirect("/audit/dashboard/")
        return redirect("requisitions_list")

    if request.method == "POST":
        title = (request.POST.get("title") or "").strip()
        justification = (request.POST.get("justification") or "").strip()
        department_id = request.POST.get("department")
        cost_center_id = request.POST.get("cost_center")
        requested_delivery_date = request.POST.get("requested_delivery_date")
        attachments = request.FILES.getlist("attachments")
        action_type = request.POST.get("action_type") or request.POST.get(
            "submit_action", "save_draft"
        )

        if not (
            title and justification and department_id and cost_center_id and requested_delivery_date
        ):
            messages.error(
                request, "Please fill in all required fields including business justification."
            )
            return redirect("requisition_create")

        if requested_delivery_date:
            try:
                from datetime import datetime

                deliv_date = datetime.strptime(
                    str(requested_delivery_date).strip(), "%Y-%m-%d"
                ).date()
                if deliv_date < timezone.now().date():
                    messages.error(request, "Required delivery date cannot be in the past.")
            except ValueError:
                messages.error(request, "Invalid delivery date format.")
                return redirect("requisition_create")

        if attachments:
            for att in attachments:
                try:
                    validate_pr_attachment(att)
                except ValidationError:
                    messages.error(request, "Invalid file format.")
                    return redirect("requisition_create")

        try:

            department = Department.objects.get(id=department_id)
            cost_center = CostCenter.objects.get(id=cost_center_id)

            if getattr(user, "cost_center", None) and str(user.cost_center.id) != str(
                cost_center.id
            ):
                messages.error(
                    request,
                    f"Authorization Error: You are only authorized to create requisitions for Cost Center '{user.cost_center.code}' ({user.cost_center.name}).",
                )
                return redirect("requisition_create")

            item_descriptions = request.POST.getlist("item_description[]") or request.POST.getlist(
                "item_description"
            )
            quantities = request.POST.getlist("quantity[]") or request.POST.getlist("quantity")
            unit_prices = request.POST.getlist("estimated_unit_price[]") or request.POST.getlist(
                "estimated_unit_price"
            )
            uoms = request.POST.getlist("unit_of_measure[]") or request.POST.getlist(
                "unit_of_measure"
            )

            line_items = []
            for i in range(len(item_descriptions)):
                desc = item_descriptions[i].strip()
                if not desc:
                    continue
                try:
                    qty_num = Decimal(str(quantities[i]))
                    if qty_num <= Decimal("0"):
                        messages.error(
                            request, f"Quantity for line item '{desc}' must be greater than zero."
                        )
                        return redirect("requisition_create")
                    if qty_num % 1 != 0:
                        messages.error(
                            request,
                            f"Quantity for line item '{desc}' must be a whole number (no decimal points allowed).",
                        )
                        return redirect("requisition_create")
                except Exception:
                    messages.error(request, f"Invalid quantity for line item '{desc}'.")
                    return redirect("requisition_create")

                try:
                    price_num = Decimal(str(unit_prices[i]))
                    if price_num <= Decimal("0"):
                        messages.error(
                            request,
                            f"Estimated unit price for line item '{desc}' must be greater than zero.",
                        )
                        return redirect("requisition_create")
                except Exception:
                    messages.error(request, f"Invalid estimated unit price for line item '{desc}'.")
                    return redirect("requisition_create")

                line_items.append(
                    {
                        "item_description": desc,
                        "quantity": quantities[i],
                        "estimated_unit_price": unit_prices[i],
                        "unit_of_measure": uoms[i] if i < len(uoms) else "EA",
                    }
                )

            if not line_items:
                messages.error(request, "Please add at least one line item.")
                return redirect("requisition_create")

            pr = create_purchase_requisition_service(
                title=title,
                justification=justification,
                requester=user,
                department=department,
                cost_center=cost_center,
                requested_delivery_date=requested_delivery_date,
                line_items=line_items,
                attachments=attachments,
            )

            if action_type in ["submit", "SUBMIT"] or "submit" in request.POST:
                submit_purchase_requisition_service(requisition=pr, user=user)
                if pr.status == PurchaseRequisition.STATUS_BUDGET_REVIEW:
                    messages.warning(
                        request,
                        f"Budget Alert: Requisition {pr.pr_number} exceeds available budget for Cost Center '{cost_center.code}' and has been routed for Budget Exception Review.",
                    )
                else:
                    messages.success(
                        request,
                        f"Purchase Requisition {pr.pr_number} created and submitted for approval successfully!",
                    )
            else:
                messages.success(
                    request, f"Purchase Requisition {pr.pr_number} created in Draft status."
                )

            return redirect("requisition_detail", pk=pr.pk)
        except Exception as e:
            messages.error(request, f"Error creating requisition: {str(e)}")
            return redirect("requisition_create")

    # GET Request
    if getattr(user, "cost_center", None):
        departments = Department.objects.filter(id=user.cost_center.department_id)
        cost_centers = CostCenter.objects.filter(id=user.cost_center.id)
    elif getattr(user, "department", None):
        departments = Department.objects.filter(id=user.department.id)
        cost_centers = CostCenter.objects.filter(department=user.department)
    else:
        departments = Department.objects.all()
        cost_centers = CostCenter.objects.all()

    cost_centers = _attach_available_budgets(cost_centers)

    return render(
        request,
        "pages/requisitions/create.html",
        {
            "departments": departments,
            "cost_centers": cost_centers,
            "user_assigned_cost_center": getattr(user, "cost_center", None),
            "today": timezone.now().date().isoformat(),
            "role_code": role_code,
            "base_layout": _resolve_requisition_layout(user, role_code),
        },
    )


def _attach_available_budgets(cost_centers):
    from django.utils import timezone

    today = timezone.now().date()

    budgets = Budget.objects.filter(
        cost_center__in=cost_centers,
        fiscal_period__start_date__lte=today,
        fiscal_period__end_date__gte=today,
        fiscal_period__is_closed=False,
    )
    budget_map = {b.cost_center_id: b.available_amount for b in budgets}
    cc_list = []
    for cc in cost_centers:
        cc.available_budget = budget_map.get(cc.id, None)
        cc_list.append(cc)
    return cc_list


def _get_pr_by_pk_or_number(pk, qs=None):
    """
    Resolves a PurchaseRequisition by either its UUID primary key or business PR number.
    Gracefully prevents invalid UUID format exceptions.
    """
    if qs is None:
        qs = PurchaseRequisition.objects.all()
    import uuid

    is_uuid = False
    try:
        uuid.UUID(str(pk))
        is_uuid = True
    except (ValueError, AttributeError, TypeError):
        is_uuid = False

    if is_uuid:
        return qs.filter(Q(pk=pk) | Q(pr_number__iexact=str(pk))).first()
    return qs.filter(pr_number__iexact=str(pk)).first()


@login_required(login_url="/login/")
def edit_view(request, pk):
    pr = _get_pr_by_pk_or_number(pk)
    if not pr:
        from django.http import Http404

        raise Http404("Purchase requisition not found.")
    if pr.requester != request.user and not request.user.is_superuser:
        messages.error(request, "You do not have permission to edit this requisition.")
        return redirect("requisitions_list")

    if pr.status != PurchaseRequisition.STATUS_DRAFT:
        messages.error(request, "Only draft requisitions can be edited.")
        return redirect("requisition_detail", pk=pr.pk)

    if request.method == "POST":
        title = (request.POST.get("title") or "").strip()
        justification = (request.POST.get("justification") or "").strip()
        department_id = request.POST.get("department")
        cost_center_id = request.POST.get("cost_center")
        requested_delivery_date = request.POST.get("requested_delivery_date")
        attachments = request.FILES.getlist("attachments")

        try:
            department = (
                Department.objects.get(id=department_id) if department_id else pr.department
            )
            cost_center = (
                CostCenter.objects.get(id=cost_center_id) if cost_center_id else pr.cost_center
            )

            # Update basic fields
            if title:
                pr.title = title
            if justification:
                pr.justification = justification
            pr.department = department
            pr.cost_center = cost_center
            if requested_delivery_date:
                try:
                    from datetime import datetime

                    deliv_date = datetime.strptime(
                        str(requested_delivery_date).strip(), "%Y-%m-%d"
                    ).date()
                    if deliv_date < timezone.now().date():
                        messages.error(request, "Required delivery date cannot be in the past.")
                        return redirect("requisition_edit", pk=pr.pk)
                except ValueError:
                    messages.error(request, "Invalid delivery date format.")
                    return redirect("requisition_edit", pk=pr.pk)
                pr.requested_delivery_date = requested_delivery_date

            if attachments:
                for att in attachments:
                    try:
                        validate_pr_attachment(att)
                    except ValidationError:
                        messages.error(request, "Invalid file format.")
                        return redirect("requisition_edit", pk=pr.pk)

            # Extract Line Items

            item_descriptions = request.POST.getlist("item_description[]")
            quantities = request.POST.getlist("quantity[]")
            unit_prices = request.POST.getlist("estimated_unit_price[]")
            uoms = request.POST.getlist("unit_of_measure[]")

            valid_items = [d.strip() for d in item_descriptions if d and d.strip()]
            if not valid_items:
                messages.error(request, "Please add at least one line item.")
                return redirect("requisition_edit", pk=pr.pk)

            # Validate all line items first before mutating database
            parsed_lines = []
            for i in range(len(item_descriptions)):
                desc = item_descriptions[i].strip()
                if not desc:
                    continue

                try:
                    qty_val = Decimal(str(quantities[i]))
                    if qty_val <= Decimal("0"):
                        messages.error(
                            request,
                            f"Quantity for line item '{desc}' must be greater than zero.",
                        )
                        return redirect("requisition_edit", pk=pr.pk)
                    if qty_val % 1 != 0:
                        messages.error(
                            request,
                            f"Quantity for line item '{desc}' must be a whole number (no decimal points allowed).",
                        )
                        return redirect("requisition_edit", pk=pr.pk)
                except Exception:
                    messages.error(request, f"Invalid quantity for line item '{desc}'.")
                    return redirect("requisition_edit", pk=pr.pk)

                try:
                    price = Decimal(str(unit_prices[i]))
                    if price <= Decimal("0"):
                        messages.error(
                            request,
                            f"Estimated unit price for line item '{desc}' must be greater than zero.",
                        )
                        return redirect("requisition_edit", pk=pr.pk)
                except Exception:
                    messages.error(request, f"Invalid estimated unit price for line item '{desc}'.")
                    return redirect("requisition_edit", pk=pr.pk)

                uom = uoms[i] if i < len(uoms) else "EA"
                parsed_lines.append(
                    {
                        "item_description": desc,
                        "quantity": qty_val,
                        "unit_of_measure": uom,
                        "estimated_unit_price": price,
                    }
                )

            if not parsed_lines:
                messages.error(request, "Please add at least one line item.")
                return redirect("requisition_edit", pk=pr.pk)

            with transaction.atomic():
                # Delete existing lines and recreate only when all inputs are verified
                pr.lines.all().delete()
                total_amount = Decimal("0.00")
                for pl in parsed_lines:
                    PRLine.objects.create(
                        requisition=pr,
                        item_description=pl["item_description"],
                        quantity=pl["quantity"],
                        unit_of_measure=pl["unit_of_measure"],
                        estimated_unit_price=pl["estimated_unit_price"],
                    )
                    total_amount += pl["quantity"] * pl["estimated_unit_price"]

                    # Validate budget before saving PR total
                    validate_budget_availability_service(
                        cost_center=cost_center, amount=Decimal(str(total_amount))
                    )

                    pr.total_amount = total_amount

                pr.save()

                if attachments:
                    for uploaded_file in attachments:
                        PRAttachment.objects.create(
                            requisition=pr,
                            uploaded_by=request.user,
                            title=uploaded_file.name,
                            file=uploaded_file,
                        )

            messages.success(request, f"Requisition {pr.pr_number} updated successfully.")
            return redirect("requisition_detail", pk=pr.pk)
        except Exception as e:
            messages.error(request, f"Error updating requisition: {str(e)}")

    # GET Request
    if getattr(request.user, "department", None):
        departments = Department.objects.filter(id=request.user.department.id)
        cost_centers = CostCenter.objects.filter(department=request.user.department)
    else:
        departments = Department.objects.all()
        cost_centers = CostCenter.objects.all()

    cost_centers = _attach_available_budgets(cost_centers)
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else Role.SUPER_ADMIN
    )

    return render(
        request,
        "pages/requisitions/edit.html",
        {
            "pr": pr,
            "departments": departments,
            "cost_centers": cost_centers,
            "today": timezone.now().date().isoformat(),
            "role_code": role_code,
            "base_layout": _resolve_requisition_layout(user, role_code),
        },
    )


@login_required(login_url="/login/")
def detail_view(request, pk):
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else Role.SUPER_ADMIN
    )
    if not user.is_superuser and (
        getattr(user, "is_vendor", False)
        or role_code in [Role.VENDOR_USER, Role.STORES_RECEIVER, Role.LEGAL_MGR]
    ):
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied("Access to Purchase Requisitions is restricted for your role.")

    # 1. Resolve PR by UUID or business PR number (e.g. PR-2026-00706)
    base_qs = PurchaseRequisition.objects.select_related(
        "requester",
        "department",
        "department__organization",
        "cost_center",
        "cost_center__department",
        "cost_center__department__organization",
    ).prefetch_related("lines", "attachments", "purchase_orders", "sourcing_events")

    pr = _get_pr_by_pk_or_number(pk, qs=base_qs)
    if not pr:
        from django.http import Http404

        raise Http404("Purchase requisition not found.")

    pr_dept_id = pr.department_id or getattr(
        getattr(pr, "cost_center", None), "department_id", None
    )
    user_dept_id = getattr(user, "department_id", None)
    user_cc_id = getattr(user, "cost_center_id", None)
    pr_cc_id = pr.cost_center_id
    is_cc_manager = bool(pr.cost_center and getattr(pr.cost_center, "manager_id", None) == user.id)

    # 2. Role-based scoping and object-level permissions
    if role_code == Role.REQUESTER and not user.is_superuser:
        is_own_pr = bool(pr.requester_id == user.id)
        is_same_dept = bool(user_dept_id and pr_dept_id == user_dept_id)
        if not (is_own_pr or is_same_dept):
            from django.core.exceptions import PermissionDenied

            raise PermissionDenied("You do not have permission to view this purchase requisition.")

    elif role_code == Role.DEPT_APPROVER and not user.is_superuser:
        is_own_pr = bool(pr.requester_id == user.id)
        is_same_dept = bool(user_dept_id and pr_dept_id and user_dept_id == pr_dept_id)
        is_same_cc = bool(user_cc_id and pr_cc_id and user_cc_id == pr_cc_id)
        is_org_approver = False
        user_org = (
            getattr(user, "organization", None)
            or getattr(user, "effective_organization", None)
            or getattr(getattr(user, "department", None), "organization", None)
        )
        if user_org:
            if pr_dept_id:
                has_own_approver = Department.objects.filter(
                    id=pr_dept_id,
                    users__role__code=Role.DEPT_APPROVER,
                    users__is_active=True,
                ).exists()
                if not has_own_approver:
                    is_org_approver = True
            else:
                is_org_approver = True

        if not (is_own_pr or is_same_dept or is_same_cc or is_cc_manager or is_org_approver):
            from django.core.exceptions import PermissionDenied

            raise PermissionDenied(
                "You do not have permission to view this department's requisition."
            )

    # 3. Multi-tenant boundary validation (strict cross-organization check)
    pr_org_ids = set()
    for candidate_org in [
        getattr(getattr(pr, "department", None), "organization", None),
        getattr(
            getattr(getattr(pr, "cost_center", None), "department", None), "organization", None
        ),
        getattr(pr.requester, "effective_organization", None),
        getattr(pr.requester, "organization", None),
        getattr(getattr(pr.requester, "department", None), "organization", None),
    ]:
        if candidate_org and candidate_org.id:
            pr_org_ids.add(candidate_org.id)

    user_org = (
        getattr(user, "effective_organization", None)
        or getattr(user, "organization", None)
        or getattr(getattr(user, "department", None), "organization", None)
        or getattr(
            getattr(getattr(user, "cost_center", None), "department", None), "organization", None
        )
    )

    if (
        user_org
        and pr_org_ids
        and user_org.id not in pr_org_ids
        and not (user.is_superuser and not user.organization_id)
    ):
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied(
            "You do not have permission to view requisitions from another organization."
        )

    pr_org = (
        getattr(getattr(pr, "department", None), "organization", None)
        or getattr(
            getattr(getattr(pr, "cost_center", None), "department", None), "organization", None
        )
        or getattr(pr.requester, "effective_organization", None)
        or getattr(pr.requester, "organization", None)
    )

    approval_history = (
        ApprovalAction.objects.filter(
            target_object_id=str(pr.id),
            target_model_name="PurchaseRequisition",
        )
        .select_related("actor")
        .order_by("-created_at")
    )

    from django.utils import timezone

    today = timezone.now().date()
    active_budget = Budget.objects.filter(
        cost_center=pr.cost_center,
        fiscal_period__start_date__lte=today,
        fiscal_period__end_date__gte=today,
        fiscal_period__is_closed=False,
    ).first()
    if not active_budget and pr.cost_center_id:
        active_budget = (
            Budget.objects.filter(
                cost_center=pr.cost_center,
                fiscal_period__is_closed=False,
            )
            .order_by("-fiscal_period__start_date")
            .first()
        )
    available_budget = active_budget.available_amount if active_budget else None
    allow_overspend = bool(active_budget.allow_overspend) if active_budget else False
    is_pending_review = pr.status in [
        PurchaseRequisition.STATUS_DRAFT,
        PurchaseRequisition.STATUS_SUBMITTED,
        PurchaseRequisition.STATUS_MANAGER_REVIEW,
        PurchaseRequisition.STATUS_BUDGET_REVIEW,
    ]
    is_budget_exceeded = bool(
        is_pending_review
        and (
            pr.status == PurchaseRequisition.STATUS_BUDGET_REVIEW
            or (
                available_budget is not None
                and (available_budget <= 0 or pr.total_amount > available_budget)
            )
        )
    )
    budget_overspend_blocked = bool(
        pr.status == PurchaseRequisition.STATUS_BUDGET_REVIEW
        and not allow_overspend
        and available_budget is not None
        and pr.total_amount > available_budget
    )

    from apps.approvals.models import ApprovalPolicy
    from apps.approvals.services import evaluate_approval_chain

    chain = evaluate_approval_chain(
        module=ApprovalPolicy.MODULE_PR,
        amount=pr.total_amount,
        department=pr.department,
        cost_center=pr.cost_center,
        organization=pr_org,
    )
    existing_approvals = ApprovalAction.objects.filter(
        target_object_id=str(pr.id),
        target_model_name="PurchaseRequisition",
        action=ApprovalAction.ACTION_APPROVE,
    ).order_by("created_at")
    current_step_index = existing_approvals.count()
    user_has_approved = existing_approvals.filter(actor=user).exists()
    user_has_rejected = ApprovalAction.objects.filter(
        target_object_id=str(pr.id),
        target_model_name="PurchaseRequisition",
        actor=user,
        action=ApprovalAction.ACTION_REJECT,
    ).exists()
    user_has_acted = user_has_approved or user_has_rejected

    can_approve = False
    current_step_info = None

    if user_has_acted and not user.is_superuser:
        can_approve = False
    elif is_budget_exceeded and role_code == Role.DEPT_APPROVER:
        can_approve = False
    elif pr.status in [
        PurchaseRequisition.STATUS_SUBMITTED,
        PurchaseRequisition.STATUS_MANAGER_REVIEW,
    ]:
        if user.is_superuser:
            can_approve = True
        elif chain and current_step_index < len(chain):
            step_info = chain[current_step_index]
            current_step_info = step_info
            req_role = step_info["approver_role"]
            specific_app = step_info["specific_approver"]
            eff_app = step_info["effective_approver"]

            if specific_app:
                if user == eff_app or user == specific_app:
                    can_approve = True
            else:
                approver_role_code = getattr(user.role, "code", None)
                if (getattr(user, "role_id", None) == req_role.id) or (
                    approver_role_code == req_role.code
                ):
                    pr_dept = pr.department or (
                        pr.cost_center.department if pr.cost_center else None
                    )
                    if req_role.code == Role.DEPT_APPROVER and pr_dept and user.department:
                        has_own_approver = (
                            User.objects.filter(
                                role__code=Role.DEPT_APPROVER,
                                department=pr_dept,
                                is_active=True,
                            )
                            .exclude(id=user.id)
                            .exists()
                        )
                        if (
                            user.department == pr_dept
                            or (pr.cost_center and user == pr.cost_center.manager)
                            or not has_own_approver
                        ):
                            can_approve = True
                    else:
                        can_approve = True
                elif (
                    role_code == Role.DEPT_APPROVER
                    and getattr(req_role, "code", None) in [Role.PROC_MGR, "PROC_MGR"]
                    and current_step_index == 0
                ):
                    pr_dept = pr.department or (
                        pr.cost_center.department if pr.cost_center else None
                    )
                    if pr_dept and user.department:
                        has_own_approver = (
                            User.objects.filter(
                                role__code=Role.DEPT_APPROVER,
                                department=pr_dept,
                                is_active=True,
                            )
                            .exclude(id=user.id)
                            .exists()
                        )
                        if (
                            user.department == pr_dept
                            or (pr.cost_center and user == pr.cost_center.manager)
                            or not has_own_approver
                        ):
                            can_approve = True
                    else:
                        can_approve = True
        elif not chain and role_code in [Role.DEPT_APPROVER, Role.SUPER_ADMIN]:
            can_approve = not user_has_approved
    elif pr.status == PurchaseRequisition.STATUS_BUDGET_REVIEW:
        if role_code in [Role.FINANCE_AP, Role.SUPER_ADMIN] or user.is_superuser:
            can_approve = not budget_overspend_blocked
        elif role_code in [Role.PROC_MGR, "PROC_MGR"]:
            can_approve = False

    can_reject = False
    if user_has_acted and not user.is_superuser:
        can_reject = False
    elif role_code in [Role.PROC_MGR, "PROC_MGR"] and not user.is_superuser:
        # Procurement Manager approves Step 2 when explicitly designated by the active
        # approval policy and the requisition is within budget; out-of-budget / BUDGET_REVIEW
        # or non-designated steps remain oversight/reject-only.
        if (
            is_budget_exceeded
            or pr.status == PurchaseRequisition.STATUS_BUDGET_REVIEW
            or pr.requester_id == user.id
        ):
            can_approve = False
        can_reject = bool(
            can_approve
            or is_budget_exceeded
            or pr.status == PurchaseRequisition.STATUS_BUDGET_REVIEW
        )
    elif pr.status == PurchaseRequisition.STATUS_BUDGET_REVIEW and (
        role_code in [Role.FINANCE_AP, Role.SUPER_ADMIN] or user.is_superuser
    ):
        can_reject = True
    elif (
        is_budget_exceeded
        and role_code in [Role.DEPT_APPROVER, Role.SUPER_ADMIN]
        and pr.status
        in [
            PurchaseRequisition.STATUS_SUBMITTED,
            PurchaseRequisition.STATUS_MANAGER_REVIEW,
        ]
    ):
        can_reject = True
    else:
        can_reject = can_approve

    latest_po = pr.purchase_orders.order_by("-created_at").first()
    latest_sourcing = pr.sourcing_events.order_by("-created_at").first()

    base_layout = _resolve_requisition_layout(user, role_code)

    return render(
        request,
        "pages/requisitions/detail.html",
        {
            "pr": pr,
            "role_code": role_code,
            "approval_history": approval_history,
            "available_budget": available_budget,
            "is_budget_exceeded": is_budget_exceeded,
            "budget_overspend_blocked": budget_overspend_blocked,
            "allow_overspend": allow_overspend,
            "base_layout": base_layout,
            "can_approve": can_approve,
            "can_reject": can_reject,
            "user_has_approved": user_has_approved,
            "user_has_rejected": user_has_rejected,
            "user_has_acted": user_has_acted,
            "current_step_info": current_step_info,
            "latest_po": latest_po,
            "latest_sourcing": latest_sourcing,
        },
    )


@login_required(login_url="/login/")
def submit_view(request, pk):
    if request.method != "POST":
        return redirect("requisitions_list")

    pr = _get_pr_by_pk_or_number(pk)
    if not pr:
        from django.http import Http404

        raise Http404("Purchase requisition not found.")

    # Check permissions
    if pr.requester != request.user and not request.user.is_superuser:
        messages.error(request, "You do not have permission to submit this requisition.")
        return redirect("requisition_detail", pk=pr.pk)

    if pr.status != PurchaseRequisition.STATUS_DRAFT:
        messages.error(request, "Only draft requisitions can be submitted.")
        return redirect("requisition_detail", pk=pr.pk)

    try:
        submit_purchase_requisition_service(requisition=pr, user=request.user)
        if pr.status == PurchaseRequisition.STATUS_BUDGET_REVIEW:
            messages.warning(
                request,
                f"Budget Alert: Requisition {pr.pr_number} exceeds available budget for Cost Center '{pr.cost_center.code}' and has been routed for Budget Exception Review.",
            )
        else:
            messages.success(
                request, f"Requisition {pr.pr_number} submitted for approval successfully."
            )
    except Exception as e:
        messages.error(request, f"Error submitting requisition: {str(e)}")

    return redirect("requisition_detail", pk=pr.pk)


@login_required(login_url="/login/")
def approve_view(request, pk):
    pr = _get_pr_by_pk_or_number(pk)
    if not pr:
        from django.http import Http404

        raise Http404("Purchase requisition not found.")
    if request.method == "POST":
        comments = request.POST.get("comments", "").strip()
        user = request.user
        role_code = getattr(user, "role_code", None) or (
            user.role.code if hasattr(user, "role") and user.role else Role.SUPER_ADMIN
        )

        pr_org_ids = set()
        for candidate_org in [
            getattr(getattr(pr, "department", None), "organization", None),
            getattr(
                getattr(getattr(pr, "cost_center", None), "department", None), "organization", None
            ),
            getattr(pr.requester, "effective_organization", None),
            getattr(pr.requester, "organization", None),
        ]:
            if candidate_org and candidate_org.id:
                pr_org_ids.add(candidate_org.id)

        user_org = getattr(user, "effective_organization", None) or getattr(
            user, "organization", None
        )
        is_authorized_actor = (
            (user.department_id and pr.department_id and user.department_id == pr.department_id)
            or (pr.cost_center and getattr(pr.cost_center, "manager_id", None) == user.id)
            or (
                user.cost_center_id
                and pr.cost_center_id
                and user.cost_center_id == pr.cost_center_id
            )
        )
        if (
            user_org
            and pr_org_ids
            and user_org.id not in pr_org_ids
            and not is_authorized_actor
            and not (user.is_superuser and not user.organization_id)
        ):
            messages.error(
                request,
                "Permission Denied: You cannot approve requisitions from another organization.",
            )
            return redirect("requisition_detail", pk=pr.pk)

        if role_code in [Role.PROC_MGR, "PROC_MGR"] and not user.is_superuser:
            from apps.approvals.models import ApprovalAction, ApprovalPolicy
            from apps.approvals.services import evaluate_approval_chain
            from apps.budgets.models import Budget

            pr_org = (
                getattr(getattr(pr, "department", None), "organization", None)
                or getattr(
                    getattr(getattr(pr, "cost_center", None), "department", None),
                    "organization",
                    None,
                )
                or getattr(pr.requester, "effective_organization", None)
                or getattr(pr.requester, "organization", None)
            )
            chain = evaluate_approval_chain(
                module=ApprovalPolicy.MODULE_PR,
                amount=pr.total_amount,
                department=pr.department,
                cost_center=pr.cost_center,
                organization=pr_org,
            )
            existing_count = ApprovalAction.objects.filter(
                target_object_id=str(pr.id),
                target_model_name="PurchaseRequisition",
                action=ApprovalAction.ACTION_APPROVE,
            ).count()
            step_info = chain[existing_count] if chain and existing_count < len(chain) else None
            available_budget = None
            if pr.cost_center:
                active_budget = (
                    Budget.objects.filter(
                        cost_center=pr.cost_center, fiscal_period__is_closed=False
                    )
                    .order_by("-fiscal_period__start_date")
                    .first()
                )
                if active_budget is not None:
                    available_budget = active_budget.available_amount
            is_budget_exceeded = bool(
                pr.status == PurchaseRequisition.STATUS_BUDGET_REVIEW
                or (
                    available_budget is not None
                    and (available_budget <= Decimal("0.00") or pr.total_amount > available_budget)
                )
            )
            is_proc_mgr_designated = bool(
                pr.status
                in [PurchaseRequisition.STATUS_SUBMITTED, PurchaseRequisition.STATUS_MANAGER_REVIEW]
                and not is_budget_exceeded
                and step_info
                and (
                    getattr(step_info.get("approver_role"), "code", None) == Role.PROC_MGR
                    or step_info.get("specific_approver") == user
                    or step_info.get("effective_approver") == user
                )
            )
            if not is_proc_mgr_designated:
                messages.error(
                    request,
                    "Permission Denied: Procurement Managers maintain approval oversight only and do not have authority to approve Purchase Requisitions.",
                )
                return redirect("requisition_detail", pk=pr.pk)

        if pr.status == PurchaseRequisition.STATUS_BUDGET_REVIEW and not (
            user.is_superuser or role_code in [Role.FINANCE_AP, Role.SUPER_ADMIN]
        ):
            messages.error(
                request,
                "Permission Denied: You do not have permission to approve a budget overrun exception.",
            )
            return redirect("requisition_detail", pk=pr.pk)
        elif pr.status in [
            PurchaseRequisition.STATUS_MANAGER_REVIEW,
            PurchaseRequisition.STATUS_SUBMITTED,
        ] and not (
            user.is_superuser
            or role_code in [Role.DEPT_APPROVER, Role.PROC_MGR, Role.FINANCE_AP, Role.SUPER_ADMIN]
        ):
            messages.error(
                request,
                "Permission Denied: You do not have permission to approve this requisition.",
            )
            return redirect("requisition_detail", pk=pr.pk)

        try:
            process_approval_action_service(
                target_object=pr, actor=request.user, action="APPROVED", comments=comments
            )
            messages.success(request, f"Requisition {pr.pr_number} approved successfully!")
        except ValidationError as ve:
            err_msg = (
                ve.messages[0]
                if hasattr(ve, "messages") and ve.messages
                else (ve.message if hasattr(ve, "message") else str(ve).strip("[]'\""))
            )
            messages.error(request, f"Approval blocked: {err_msg}")
        except Exception as e:
            err_msg = str(e).strip("[]'\"")
            messages.error(request, f"Approval error: {err_msg}")
    referer = request.META.get("HTTP_REFERER")
    if referer:
        return redirect(referer)
    return redirect("requisition_detail", pk=pr.pk)


@login_required(login_url="/login/")
def reject_view(request, pk):
    pr = _get_pr_by_pk_or_number(pk)
    if not pr:
        from django.http import Http404

        raise Http404("Purchase requisition not found.")
    if request.method == "POST":
        comments = request.POST.get("comments", "").strip() or "Rejected by Approver."
        user = request.user
        role_code = getattr(user, "role_code", None) or (
            user.role.code if hasattr(user, "role") and user.role else Role.SUPER_ADMIN
        )

        pr_org_ids = set()
        for candidate_org in [
            getattr(getattr(pr, "department", None), "organization", None),
            getattr(
                getattr(getattr(pr, "cost_center", None), "department", None), "organization", None
            ),
            getattr(pr.requester, "effective_organization", None),
            getattr(pr.requester, "organization", None),
        ]:
            if candidate_org and candidate_org.id:
                pr_org_ids.add(candidate_org.id)

        user_org = getattr(user, "effective_organization", None) or getattr(
            user, "organization", None
        )
        is_authorized_actor = (
            (user.department_id and pr.department_id and user.department_id == pr.department_id)
            or (pr.cost_center and getattr(pr.cost_center, "manager_id", None) == user.id)
            or (
                user.cost_center_id
                and pr.cost_center_id
                and user.cost_center_id == pr.cost_center_id
            )
        )
        if (
            user_org
            and pr_org_ids
            and user_org.id not in pr_org_ids
            and not is_authorized_actor
            and not (user.is_superuser and not user.organization_id)
        ):
            messages.error(
                request,
                "Permission Denied: You cannot reject requisitions from another organization.",
            )
            return redirect("requisition_detail", pk=pr.pk)

        if role_code in [Role.PROC_MGR, "PROC_MGR"] and not user.is_superuser:
            available_budget = None
            if pr.cost_center:
                from apps.budgets.models import Budget

                active_budget = (
                    Budget.objects.filter(
                        cost_center=pr.cost_center, fiscal_period__is_closed=False
                    )
                    .order_by("-fiscal_period__year", "-fiscal_period__period_number")
                    .first()
                )
                if active_budget is not None:
                    available_budget = active_budget.available_amount
            is_budget_exceeded = bool(
                pr.status == PurchaseRequisition.STATUS_BUDGET_REVIEW
                or (
                    available_budget is not None
                    and (available_budget <= Decimal("0.00") or pr.total_amount > available_budget)
                )
            )
            if not is_budget_exceeded and pr.status != PurchaseRequisition.STATUS_BUDGET_REVIEW:
                messages.error(
                    request,
                    "Permission Denied: Procurement Managers may only reject requisitions that exceed budget limits. Within-budget requisitions are reviewed by Procurement Executives.",
                )
                return redirect("requisition_detail", pk=pr.pk)

        if pr.status == PurchaseRequisition.STATUS_BUDGET_REVIEW and not (
            user.is_superuser or role_code in [Role.FINANCE_AP, Role.PROC_MGR, Role.SUPER_ADMIN]
        ):
            messages.error(
                request,
                "Permission Denied: You do not have permission to reject a budget overrun exception.",
            )
            return redirect("requisition_detail", pk=pr.pk)
        elif pr.status in [
            PurchaseRequisition.STATUS_MANAGER_REVIEW,
            PurchaseRequisition.STATUS_SUBMITTED,
        ] and not (
            user.is_superuser
            or role_code in [Role.DEPT_APPROVER, Role.PROC_MGR, Role.FINANCE_AP, Role.SUPER_ADMIN]
        ):
            messages.error(
                request, "Permission Denied: You do not have permission to reject this requisition."
            )
            return redirect("requisition_detail", pk=pr.pk)

        try:
            process_approval_action_service(
                target_object=pr, actor=request.user, action="REJECTED", comments=comments
            )
            messages.success(request, f"Requisition {pr.pr_number} rejected.")
        except Exception as e:
            messages.error(request, f"Rejection error: {str(e)}")
    referer = request.META.get("HTTP_REFERER")
    if referer:
        return redirect(referer)
    return redirect("requisition_detail", pk=pr.pk)


@login_required(login_url="/login/")
def cancel_view(request, pk):
    if request.method == "POST":
        pr = _get_pr_by_pk_or_number(pk)
        if not pr:
            from django.http import Http404

            raise Http404("Purchase requisition not found.")

        if pr.requester != request.user and not request.user.is_superuser:
            messages.error(request, "You do not have permission to cancel this requisition.")
            return redirect("requisition_detail", pk=pr.pk)

        allowed_cancel_statuses = [
            PurchaseRequisition.STATUS_DRAFT,
            PurchaseRequisition.STATUS_SUBMITTED,
            PurchaseRequisition.STATUS_MANAGER_REVIEW,
            PurchaseRequisition.STATUS_BUDGET_REVIEW,
        ]

        if pr.status not in allowed_cancel_statuses:
            messages.error(
                request, "This requisition has progressed too far to be cancelled by the requester."
            )
            return redirect("requisition_detail", pk=pr.pk)

        try:
            with transaction.atomic():
                prev_status = pr.status
                pr.status = PurchaseRequisition.STATUS_CANCELLED
                pr.save(update_fields=["status", "updated_at"])

                from apps.audit.models import AuditLog

                AuditLog.objects.create(
                    actor=request.user,
                    action=AuditLog.ACTION_UPDATE,
                    target_model="PurchaseRequisition",
                    target_object_id=str(pr.pk),
                    previous_state={"status": prev_status},
                    new_state={"status": PurchaseRequisition.STATUS_CANCELLED},
                    ip_address=request.META.get("REMOTE_ADDR", ""),
                )

                # Release active budget reservations and restore available budget
                from apps.budgets.services import release_budget_reservation_service

                release_budget_reservation_service(
                    requisition=pr, user=request.user, reason="PR Cancelled by Requester"
                )

            messages.success(request, f"Requisition {pr.pr_number} has been cancelled.")
        except Exception as e:
            messages.error(request, f"Error cancelling requisition: {str(e)}")

        return redirect("requisition_detail", pk=pr.pk)

    return redirect("requisitions_list")


@login_required(login_url="/login/")
def delete_view(request, pk):
    pr = _get_pr_by_pk_or_number(pk)
    if not pr:
        from django.http import Http404

        raise Http404("Purchase requisition not found.")
    if pr.status == PurchaseRequisition.STATUS_DRAFT and (
        pr.requester == request.user or request.user.is_superuser
    ):
        pr.delete()
        messages.success(request, "Draft requisition deleted successfully.")
        return redirect("requisitions_list")
    messages.error(request, "Cannot delete requisition.")
    return redirect("requisition_detail", pk=pr.pk)


@login_required(login_url="/login/")
def attachment_download_view(request, pk, attachment_id):
    """
    Securely serves / downloads a PR supporting document attachment with RBAC,
    department/organization scoping, and audit logging.
    """
    import mimetypes

    from django.core.exceptions import PermissionDenied

    from apps.audit.models import AuditLog

    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else Role.SUPER_ADMIN
    )

    pr = _get_pr_by_pk_or_number(pk)
    if not pr:
        from django.http import Http404

        raise Http404("Purchase requisition not found.")

    # Scoping check
    if role_code == Role.REQUESTER and pr.requester != user:
        raise PermissionDenied(
            "You do not have permission to access attachments for this requisition."
        )

    if not user.is_superuser and role_code not in [
        Role.FINANCE_AP,
        Role.AUDITOR,
        Role.PROC_MGR,
        Role.PROC_EXEC,
        Role.SUPER_ADMIN,
    ]:
        user_dept = getattr(user, "department", None)
        user_org = getattr(user_dept, "organization", None) if user_dept else None
        pr_org = getattr(getattr(pr, "department", None), "organization", None)
        if user_org and pr_org and user_org.id != pr_org.id:
            raise PermissionDenied(
                "You do not have permission to view requisitions from another organization."
            )
        if (
            role_code == Role.DEPT_APPROVER
            and user_dept
            and pr.department
            and user_dept.id != pr.department.id
        ):
            has_own_approver = (
                User.objects.filter(
                    role__code=Role.DEPT_APPROVER,
                    department=pr.department,
                    is_active=True,
                )
                .exclude(id=user.id)
                .exists()
            )
            if has_own_approver:
                raise PermissionDenied(
                    "You do not have permission to access attachments for another department's requisition."
                )

    attachment = get_object_or_404(PRAttachment, pk=attachment_id, requisition=pr)

    file_path = None
    if (
        attachment.file
        and hasattr(attachment.file, "path")
        and os.path.exists(attachment.file.path)
    ):
        file_path = attachment.file.path
    else:
        try:
            from .utils import ensure_attachment_file_exists

            file_path = ensure_attachment_file_exists(attachment)
        except Exception:
            file_path = None

    if not file_path or not os.path.exists(file_path):
        messages.error(request, "Requested supporting document file was not found on storage.")
        return redirect("requisition_detail", pk=pr.pk)

    action = request.GET.get("action", "download")
    as_attachment = action != "view"

    AuditLog.objects.create(
        actor=user,
        action=AuditLog.ACTION_EXPORT,
        target_model="PRAttachment",
        target_object_id=str(attachment.id),
        new_state={
            "pr_number": pr.pr_number,
            "attachment_title": attachment.title,
            "file_name": os.path.basename(file_path),
            "access_type": action,
        },
    )

    content_type, _ = mimetypes.guess_type(file_path)
    if not content_type and attachment.file and attachment.file.name:
        content_type, _ = mimetypes.guess_type(attachment.file.name)
    if not content_type and attachment.title:
        content_type, _ = mimetypes.guess_type(attachment.title)
    if not content_type:
        content_type = (
            "application/pdf" if file_path.lower().endswith(".pdf") else "application/octet-stream"
        )

    filename = attachment.title or os.path.basename(file_path)
    ext = getattr(attachment, "file_extension", "")
    if ext and not filename.lower().endswith(f".{ext.lower()}"):
        filename = f"{filename}.{ext}"

    response = FileResponse(
        open(file_path, "rb"),
        as_attachment=as_attachment,
        filename=filename if as_attachment else None,
        content_type=content_type,
    )
    if not as_attachment:
        response["Content-Disposition"] = f'inline; filename="{filename}"'
    return response
