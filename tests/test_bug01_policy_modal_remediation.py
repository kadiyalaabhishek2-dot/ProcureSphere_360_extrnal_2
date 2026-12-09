import re
from pathlib import Path

import pytest
from django.test import Client
from django.urls import reverse

from apps.accounts.models import Role, User
from apps.approvals.models import ApprovalPolicy
from apps.organization.models import Organization


@pytest.fixture
def superadmin_policy_client(db):
    role, _ = Role.objects.get_or_create(code=Role.SUPER_ADMIN, defaults={"name": "Super Admin"})
    admin_user = User.objects.create_superuser(
        email="bug01_sa@procuresphere.local",
        password="SuperPassword123!",
        role=role,
    )
    client = Client()
    client.force_login(admin_user)
    return client, admin_user


@pytest.mark.django_db
def test_policies_page_has_single_modal_container_and_fallback_close_control(
    superadmin_policy_client,
):
    """
    BUG-01: /superadmin/policies/ must render a single #modal-container and
    #modal-content-body (from base.html) with a built-in close control and
    HTMX error fallback so clicking Add Policy never traps users on a blank overlay.
    """
    client, _ = superadmin_policy_client
    resp = client.get(reverse("superadmin:policies"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")

    assert 'id="addNewPolicyBtn"' in html
    assert 'hx-get="/superadmin/policies/create/"' in html
    assert html.count('id="modal-container"') == 1
    assert html.count('id="modal-content-body"') == 1
    assert 'id="modal-container" class="modal fade" tabindex="-1" aria-hidden="true"' in html
    assert "htmx:responseError" in html
    assert "htmx:sendError" in html
    assert "renderModalFallbackState" in html


def test_policy_templates_have_no_multiline_django_tags():
    """
    BUG-01 root cause guard: ensure Django {% ... %} and {{ ... }} tags in
    Approval Policy templates are never split across newlines.
    """
    pattern = re.compile(r"(\{%[^%]*?\n[^%]*?%\}|\{\{[^}]*?\n[^}]*?\}\})")
    for rel_path in (
        "templates/pages/dashboards/superadmin/policies.html",
        "templates/pages/dashboards/superadmin/policy_form.html",
        "templates/pages/dashboards/superadmin/policy_detail.html",
    ):
        text = Path(rel_path).read_text(encoding="utf-8")
        matches = pattern.findall(text)
        assert not matches, f"Found multiline Django tags in {rel_path}: {matches}"


@pytest.mark.django_db
def test_policy_create_modal_renders_title_content_close_and_errors(
    superadmin_policy_client,
):
    """
    BUG-01: GET /superadmin/policies/create/ returns HTTP 200 with a valid
    modal title, close button, form body, and properly evaluated field errors.
    """
    client, _ = superadmin_policy_client
    url = reverse("superadmin:policy_create")

    resp = client.get(url, HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")

    assert "Create Enterprise Approval Policy" in html
    assert 'data-bs-dismiss="modal"' in html
    assert 'class="btn-close' in html
    assert 'id="policyForm"' in html
    assert "{%" not in html
    assert "{{" not in html

    err_resp = client.post(
        url,
        {"name": "", "module": "", "min_amount": ""},
        HTTP_HX_REQUEST="true",
    )
    assert err_resp.status_code == 200
    err_html = err_resp.content.decode("utf-8")
    assert "Policy Name is required." in err_html
    assert "form.name.errors.0" not in err_html
    assert "{{" not in err_html


@pytest.mark.django_db
def test_policy_edit_modal_renders_title_without_raw_template_tags(
    superadmin_policy_client,
):
    """
    BUG-01 companion check: Edit Policy modal also renders a clean title
    with no literal {% else %} text leaked from multiline tags.
    """
    client, _ = superadmin_policy_client
    org = Organization.objects.create(name="BUG01 Test Org", code="BUG01ORG")
    policy = ApprovalPolicy.objects.create(
        organization=org,
        name="Standard Capex Policy",
        module=ApprovalPolicy.MODULE_PR,
        min_amount=0,
        is_active=True,
        status=ApprovalPolicy.STATUS_ACTIVE,
    )

    resp = client.get(
        reverse("superadmin:policy_edit", kwargs={"policy_id": policy.pk}),
        HTTP_HX_REQUEST="true",
    )
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "Edit Approval Policy: Standard Capex Policy" in html
    assert "Create Enterprise Approval Policy" not in html
    assert "{%" not in html
    assert "{{" not in html


@pytest.mark.django_db
def test_policy_create_modal_blocks_non_superadmin():
    """Negative RBAC check for /superadmin/policies/create/."""
    req_role, _ = Role.objects.get_or_create(code=Role.REQUESTER, defaults={"name": "Requester"})
    req_user = User.objects.create_user(
        email="bug01_req@procuresphere.local",
        password="RequesterPassword123!",
        role=req_role,
    )
    client = Client()
    client.force_login(req_user)

    resp = client.get(reverse("superadmin:policy_create"), HTTP_HX_REQUEST="true")
    assert resp.status_code in (302, 403)
