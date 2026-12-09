# Proof of Evidence — RBAC & Authorization Report Remediation (`ProcureSphere_360_RBAC_Authorization_Testing_Report.xlsx`)

- **Branch:** `feature/Pexecutive`
- **Base Commit:** `b7993fc` (built on `origin/staging` merge `0fa50b6` / hardening commit `752bffa`)
- **Report Analyzed:** `ProcureSphere_360_RBAC_Authorization_Testing_Report.xlsx` (Execution Date: `2026-12-09 13:11:48`, target: `https://procuresphere-360-extrnal.onrender.com`, `671` Test Cases: `468 PASS`, `56 FAIL`, `10 BLOCKED`, `137 SKIPPED`)
- **Date Verified Locally:** `2026-12-09`
- **Scope:** Remediate all genuine, unfixed backend RBAC, HTTP 500, and tenant/department isolation defects identified in the QA report without regressing documented role permissions (`docs/rbac_matrix.md`, `docs/assumptions.md`) or active role workflows.

---

## 1. Executive Summary & Report Reconciliation

An evidence-based triage of all **671** test cases in the Render RBAC test report revealed four distinct categories:

| Report Status / Category | Count | Triage Classification | Action Taken |
|---|---:|---|---|
| **BLOCKED (`/logout/`)** — `RBAC-074`, `RBAC-661`, `RBAC-662` | 3 | **Already fixed in `752bffa` (Render deployment stale)** | Verified `portal_logout_view` supports both `GET` & `POST` (`26/26` passing in `tests/test_browser_navigation_and_signout_guard.py`). Re-deploying current code resolves on Render. |
| **BLOCKED (`/invoices/matching/`, `/invoices/1/`)** — `RBAC-425`, `428`, `429`, `430`, `431`, `433`, `639` | 7 | **Genuine unfixed backend defect (HTTP 500)** | **Fixed:** Added `parse_uuid_or_404` + queryset org-scoping across invoice/receipt/scorecard/contract UUID views so invalid non-UUID IDs return clean `404` (while keeping `403` for unauthorized roles). |
| **FAIL (`/approvals/` unauthorized roles)** — `RBAC-338`, `341`, `343` *(+ hidden fallback & cross-org bugs)* | 3 | **Genuine unfixed backend defect (200 OK leak)** | **Fixed:** Added explicit role allowlist on `approvals_inbox_view`, eliminated dangerous `Role.SUPER_ADMIN` role-less fallback (`None` fail-closed), org-scoped `FINANCE_AP`/Admin queries & POST actions, blocked `PROC_EXEC` POST, and restricted/org-scoped `delegation_view`. |
| **FAIL (`/reports/` unauthorized roles)** — `RBAC-506`, `507` *(+ horizontal module/export leak)* | 2 | **Genuine unfixed backend defect (200 OK leak)** | **Fixed:** Added `_require_reports_hub_access` + `_ROLE_REPORT_HUB_ALLOWLIST` in `dashboard_view` and `generate_view`; `REQUESTER`, `DEPT_APPROVER`, `VENDOR_USER`, and unassigned roles receive `403`. Operational roles restricted to domain-appropriate report types. |
| **Defense-in-Depth Hardening (`RBAC-535`, `RBAC-367`)** | 2 *(overlap with FAIL rows)* | **Unscoped fallbacks / missing dept filter** | **Fixed:** Replaced unscoped `Vendor.objects.first()` admin fallback in `vendor_required` with `scope_vendors_queryset(...)`; added department scoping for department-bound `DEPT_APPROVER` in `scope_purchase_orders_queryset`. |
| **FAIL (Documented Access / Sidebar Workflows / Safe Redirects / Super Admin)** | 51 *(total `56` FAIL = `3 + 2 + 51`)* | **Intentionally retained per spec & regression tests** | Preserved intentionally so working RBAC features, sidebars, `docs/rbac_matrix.md` Read permissions, and security redirects do not regress (see Section 3). |
| **SKIPPED (`404` endpoints)** | 137 | **54 non-v1 `/api/...` paths + 83 non-existent UI routes** | No code defect; API endpoints live under `/api/v1/` (with UUID PKs). |
| **Invalid `PASS` IDOR Cases (`RBAC-616`..`RBAC-630`)** | 15 *(within `468 PASS`)* | **False negative in QA script** | Probes targeted `/api/<resource>/1/` (no `/v1/`) and marked `404` as `PASS`. Recommend re-testing IDOR against `/api/v1/` with real cross-org/cross-user UUIDs. |

---

## 2. Detailed Fixes Implemented (Code + Root Cause)

### Fix 1 — Non-UUID Path Parameter Crashes (`HTTP 500` → `HTTP 404`) & Cross-Org Detail Scoping
- **Addresses Report TCs:** `RBAC-425`, `RBAC-428`, `RBAC-429`, `RBAC-430`, `RBAC-431`, `RBAC-433` (`/invoices/matching/`), `RBAC-639` (`/invoices/1/`), plus defensive coverage on sibling `<str:...>` UUID views.
- **Root Cause:**
  1. `src/apps/invoices/urls.py` defines `<str:invoice_id>/`, `<str:exception_id>/`, and `<str:grn_id>/` routes before `<str:invoice_id>` can distinguish literal slugs like `matching` or integer IDs like `1`. Passing `"matching"` or `"1"` into `get_object_or_404(SupplierInvoice, id=invoice_id)` caused Django's `UUIDField.to_python()` to raise `django.core.exceptions.ValidationError` instead of `Http404`, crashing permitted requests with an unhandled `HTTP 500` (exposed as a Python traceback while Render ran `DEBUG=True`).
  2. Several invoice action endpoints (`validate_invoice_view`, `resolve_exception_view`, `pay_invoice_view`, `approve_invoice_view`, `reject_invoice_view`, `request_correction_view`, `finance_receipt_detail_view`) queried `SupplierInvoice`, `MatchException`, or `GoodsReceipt` directly without `scope_invoices_queryset(...)` / organization scoping.
- **Files & Symbols Changed:**
  - `src/apps/core/validators.py` (`parse_uuid_or_404`): Added reusable UUID parser helper raising `Http404(f"{label} not found.")` on invalid strings.
  - `src/apps/invoices/views.py`: Applied `parse_uuid_or_404` **after** `_enforce_internal_invoice_access(...)` across `invoice_detail_view`, `validate_invoice_view`, `exception_detail_view`, `resolve_exception_view`, `pay_invoice_view`, `approve_invoice_view`, `reject_invoice_view`, `request_correction_view`, and `finance_receipt_detail_view`, and enforced `scope_invoices_queryset(...)` / `resolve_user_scope_organization(...)` on all lookup querysets.
  - `src/apps/contracts/views.py`: Added `parse_uuid_or_404` on `milestone_toggle_view` and `obligation_toggle_view`.
  - `src/apps/scorecards/views.py`: Added `parse_uuid_or_404` on `scorecard_vendor_detail_view` after the existing `can_view_scorecards` check.
- **Security Guarantee:** Role permission checks execute **before** UUID parsing, so denied roles (`REQUESTER`, `DEPT_APPROVER`, `LEGAL_MGR`, `VENDOR_USER`) continue to receive `403 Forbidden`, while permitted roles hitting malformed/non-UUID IDs receive `404 Not Found` instead of `500`.

### Fix 2 — `/approvals/` (`approvals_inbox_view`), POST Actions, & `/approvals/delegation/` Hardening
- **Addresses Report TCs:** `RBAC-338` (`PROC_EXEC`), `RBAC-341` (`STORES_RECEIVER`), `RBAC-343` (`AUDITOR`).
- **Root Cause:**
  1. `approvals_inbox_view` (`src/apps/approvals/views.py`) only explicitly blocked `VENDOR_USER` and redirected `PROC_MGR`, letting `PROC_EXEC`, `STORES_RECEIVER`, `AUDITOR`, and role-less accounts enter the inbox (`200 OK`).
  2. `approvals_inbox_view` defaulted users with no `role` to `Role.SUPER_ADMIN` (`if hasattr(user, "role") and user.role else Role.SUPER_ADMIN`), a critical fail-open fallback.
  3. The `else:` branch in `_get_approval_querysets` (used for `FINANCE_AP` and org-bound `SUPER_ADMIN`) returned unfiltered `PurchaseRequisition.objects.filter(...)` across all organizations, and `_handle_approval_post` queried `PurchaseRequisition.objects.get(id=pr_id)` without org filtering or blocking `PROC_EXEC`.
  4. `delegation_view` allowed any logged-in internal user to view/set approval delegates across organizations.
- **Files & Symbols Changed (`src/apps/approvals/views.py`):**
  - `approvals_inbox_view`: Changed role-less fallback from `Role.SUPER_ADMIN` to `None`; enforced explicit `allowed_inbox_roles` (`SUPER_ADMIN`, `DEPT_APPROVER`, `FINANCE_AP`, `LEGAL_MGR`, `REQUESTER`; `PROC_MGR` redirects to `/manager/approvals/`). `STORES_RECEIVER`, `PROC_EXEC`, `AUDITOR`, `VENDOR_USER`, and unassigned roles now receive `403 Forbidden`.
  - `_get_approval_querysets`: Scoped `else:` branch via `resolve_user_scope_organization(user)` (`FINANCE_AP` and org-bound `SUPER_ADMIN` only see PRs in their own organization; global superuser / unscoped `SUPER_ADMIN` keeps global view; unresolvable non-global scopes fail closed to `.none()`); extended `DEPT_APPROVER` fallback Q filter to include `cost_center__department__organization=user_org`.
  - `_handle_approval_post`: Added `Role.PROC_EXEC` to the blocked POST roles list and filtered `PurchaseRequisition` lookup with `resolve_user_scope_organization(request.user)`.
  - `delegation_view`: Restricted access to `allowed_delegation_roles` (`SUPER_ADMIN`, `DEPT_APPROVER`, `PROC_MGR`, `FINANCE_AP`) raising `403` for other roles (`REQUESTER`, `STORES_RECEIVER`, `AUDITOR`, `PROC_EXEC`, `LEGAL_MGR`, `VENDOR_USER`); filtered `eligible_delegates` and POST `delegate_qs` to active approver roles within `resolve_user_scope_organization(user)` (or `.none()` for non-superusers without an organization).

### Fix 3 — `/reports/`, `/reports/hub/`, & `/reports/generate/` Role Allowlists & Export Enforcement
- **Addresses Report TCs:** `RBAC-506` (`REQUESTER`), `RBAC-507` (`DEPT_APPROVER`).
- **Root Cause:**
  1. `dashboard_view` (`/reports/` & `/reports/hub/`) and `generate_view` (`/reports/generate/`) in `src/apps/reports/views.py` only blocked `VENDOR_USER`, returning `200 OK` to `REQUESTER` and `DEPT_APPROVER` and accepting arbitrary `report_type` submissions on `POST /reports/generate/`.
- **Files & Symbols Changed (`src/apps/reports/views.py`):**
  - Added `_ROLE_REPORT_HUB_ALLOWLIST` and `_require_reports_hub_access(request)`:
    - `REQUESTER`, `DEPT_APPROVER`, `VENDOR_USER`, and unassigned roles are denied with `403 Forbidden`.
    - `SUPER_ADMIN` / `AUDITOR`: `_ALL_REPORT_TYPES` (operational + `audit_log`).
    - `PROC_MGR` / `PROC_EXEC` / `FINANCE_AP`: `_OPERATIONAL_REPORT_TYPES` (excludes `audit_log`).
    - `LEGAL_MGR`: `_LEGAL_REPORT_TYPES` (`contract_expiry`, `contract_obligation`, `obligation`, `po_status`, `sourcing_cycle`, `sourcing_cycle_time`).
    - `STORES_RECEIVER`: `_STORES_REPORT_TYPES` (`receipt_rejection`, `po_status`).
  - Applied `_require_reports_hub_access` in both `dashboard_view` (filtering displayed `reports` cards to `allowed_report_types`) and `generate_view` (enforcing `report_type in allowed_report_types` before creating `ExportJob`, raising `403 PermissionDenied` on horizontal module export attempts).

### Fix 4 — Vendor Admin Portal Fallback & Department Approver PO Scoping
- **Files & Symbols Changed:**
  - `src/apps/vendors/vendor_dashboard_views.py` (`vendor_required`): Replaced unscoped `vendor = Vendor.objects.first()` fallback for admins with `vendor = scope_vendors_queryset(Vendor.objects.all(), request.user).first()` so an organization-bound `SUPER_ADMIN` cannot silently attach another organization's vendor when previewing `/vendor/`.
  - `src/apps/orders/selectors.py` (`scope_purchase_orders_queryset`): Added explicit scoping when `role_code == Role.DEPT_APPROVER` and `user.department_id` is set (`created_by=user`, `requisition__requester=user`, `cost_center__department_id=dept_id`, `requisition__department_id=dept_id`, or `cost_center__manager=user`), aligning PO visibility with `docs/rbac_matrix.md` (`R (Dept)`) while letting organization-wide `DEPT_APPROVER` accounts (`department=None`) retain org-wide visibility.

---

## 3. Reconciliation of Report Items Intentionally Not Changed

Changing the items below would conflict with documented requirements in `docs/rbac_matrix.md` / `docs/assumptions.md`, remove active navigation workflows, or break existing test suites:

1. **Already Fixed on Repository `HEAD` (`752bffa`), Stale on Render (`3 BLOCKED`):**
   - `RBAC-074`, `RBAC-661`, `RBAC-662` (`/logout/`): `portal_logout_view` in `src/apps/accounts/views.py` accepts both `GET` and `POST` in `752bffa`/`HEAD` (`test_browser_navigation_and_signout_guard.py` verified `26/26` pass). Render returned `405` because it was running an older build.
2. **Intentionally Permitted Operational Workflows on `/approvals/` & `/reports/` (`6 FAIL`):**
   - `/approvals/` (`3 FAIL`): `RBAC-336` (`REQUESTER` — read-only own-PR tracker linked from `"My Approvals"` in `templates/layouts/requester_base.html`), `RBAC-340` (`FINANCE_AP` — budget exception approval participant, now org-scoped), `RBAC-342` (`LEGAL_MGR` — contract review inbox linked from `templates/layouts/legal_base.html` and asserted by `tests/test_legal_manager_consolidated_bugfixes.py`).
   - `/reports/` (`3 FAIL`): `RBAC-508` (`PROC_EXEC`), `RBAC-511` (`STORES_RECEIVER` — asserted by `tests/test_stores_persistent_navigation.py`), `RBAC-512` (`LEGAL_MGR` — asserted by `tests/test_legal_manager_consolidated_bugfixes.py`). Now restricted via `_ROLE_REPORT_HUB_ALLOWLIST`.
3. **Documented Read (`R`) / Dept Read Access per `docs/rbac_matrix.md` (`24 FAIL`):**
   - `/requisitions/`: `RBAC-307` (`DEPT_APPROVER`), `RBAC-310` (`FINANCE_AP`), `RBAC-313` (`AUDITOR`)
   - `/sourcing-events/`: `RBAC-360` (`FINANCE_AP`), `RBAC-362` (`LEGAL_MGR`), `RBAC-363` (`AUDITOR`)
   - `/purchase-orders/`: `RBAC-367` (`DEPT_APPROVER` — now dept-scoped when `department_id` is set), `RBAC-371` (`STORES_RECEIVER`), `RBAC-372` (`LEGAL_MGR`), `RBAC-373` (`AUDITOR`)
   - `/invoices/`: `RBAC-421` (`STORES_RECEIVER`), `RBAC-423` (`AUDITOR`)
   - `/receipts/`: `RBAC-449` (`PROC_MGR`), `RBAC-450` (`FINANCE_AP`), `RBAC-453` (`AUDITOR`)
   - `/contracts/`: `RBAC-478` (`PROC_EXEC`), `RBAC-480` (`FINANCE_AP`), `RBAC-483` (`AUDITOR`)
   - `/budgets/`: `RBAC-526` (`REQUESTER` — read-only budget availability visibility), `RBAC-528` (`PROC_EXEC`), `RBAC-533` (`AUDITOR`)
   - `/vendors/`: `RBAC-570` (`FINANCE_AP`), `RBAC-572` (`LEGAL_MGR`), `RBAC-573` (`AUDITOR`)
4. **Super Admin Global Dashboard Oversight (`10 FAIL`):**
   - `RBAC-295, 325, 345, 375, 395, 435, 465, 485, 535, 545`: `dashboard_role_required` grants `SUPER_ADMIN` cross-module administrative visibility (asserted for `/vendor/` by `tests/test_phase2_comprehensive_qa_remediation.py`; org-scoped fallback hardened in Fix 4).
5. **Security Redirect Denials (`11 FAIL`):**
   - `/admin/` (`RBAC-576..583, 656, 657`): `_safe_admin_login` intentionally intercepts non-staff/non-superuser access to `/admin/` and redirects cleanly to the user's own dashboard instead of exposing Django admin login (asserted by `tests/test_all_superadmin_and_admin_urls_and_buttons.py`).
   - `/purchase-orders/` (`RBAC-366`): `REQUESTER` is intentionally redirected to `/requisitions/` when hitting `/purchase-orders/` rather than granted access.

---

## 4. Automated Test & Verification Evidence

All checks below were executed **after the final code and formatting edits**:

### 4.1 Code Quality & System Checks
- **Lint (`ruff`) on all 9 modified/added files:**
  ```powershell
  ruff check src/apps/core/validators.py src/apps/invoices/views.py src/apps/contracts/views.py src/apps/scorecards/views.py src/apps/approvals/views.py src/apps/reports/views.py src/apps/vendors/vendor_dashboard_views.py src/apps/orders/selectors.py tests/test_rbac_report_remediation.py
  ```
  Result: `Command exited with code 0.` (`All checks passed!`)
- **Formatting (`black --check`) on all 9 modified/added files:**
  ```powershell
  black --check src/apps/core/validators.py src/apps/invoices/views.py src/apps/contracts/views.py src/apps/scorecards/views.py src/apps/approvals/views.py src/apps/reports/views.py src/apps/vendors/vendor_dashboard_views.py src/apps/orders/selectors.py tests/test_rbac_report_remediation.py
  ```
  Result: `Command exited with code 0.` (`9 files would be left unchanged.`)
- **Django System Check:**
  ```powershell
  $env:DJANGO_SETTINGS_MODULE="config.settings.test"; python manage.py check
  ```
  Result: `Command exited with code 0.` (`System check identified 1 issue (0 silenced).` — 1 pre-existing warning `axes.W006`).

### 4.2 Dedicated Remediation Test Suite (`tests/test_rbac_report_remediation.py`)
```powershell
pytest tests/test_rbac_report_remediation.py -v
```
Result: **`35 passed in 22.03s`** (0 failed, 0 skipped):
- `TestNonUuidRoutesNeverReturn500` (`21` cases):
  - `/invoices/matching/` and `/invoices/1/` return `404` (never `500`) across `SUPER_ADMIN`, `PROC_EXEC`, `PROC_MGR`, `FINANCE_AP`, `STORES_RECEIVER`, `AUDITOR`.
  - `/invoices/matching/` and `/invoices/1/` preserve `403` for `REQUESTER`, `DEPT_APPROVER`, `LEGAL_MGR`, `VENDOR_USER`.
  - `/invoices/validate/1/`, `/invoices/exceptions/1/`, `/invoices/exceptions/1/resolve/`, `/invoices/1/pay/`, `/invoices/1/approve/`, `/invoices/1/reject/`, `/invoices/1/request-correction/`, `/invoices/receipts/1/`, `/scorecards/vendor/1/`, `/contracts/<uuid>/milestones/not-a-uuid/toggle/`, and `/contracts/<uuid>/obligations/not-a-uuid/toggle/` return `404` (never `500`).
- `TestApprovalsInboxHardening` (`7` cases):
  - `STORES_RECEIVER`, `PROC_EXEC`, `AUDITOR`, `VENDOR_USER`, and role-less (`NO_ROLE`) users receive `403` on `/approvals/` and `/approvals/inbox/`.
  - `DEPT_APPROVER`, `FINANCE_AP`, `LEGAL_MGR`, `REQUESTER` preserve `200`, `FINANCE_AP` sees only own-org PRs and cannot approve cross-org PRs via POST.
  - `delegation_view` returns `403` for `REQUESTER` and restricts `DEPT_APPROVER` candidate lists and POST submissions to active approvers in the same organization.
- `TestReportsHubHardening` (`5` cases):
  - `REQUESTER`, `DEPT_APPROVER`, `VENDOR_USER`, and `NO_ROLE` receive `403` on `GET /reports/`, `GET /reports/hub/`, and `POST /reports/generate/`.
  - `STORES_RECEIVER` sees only `receipt_rejection` / `po_status` (blocked `403` on `audit_log` / `spend_analytics` export); `LEGAL_MGR` sees legal/contract modules (blocked `403` on `audit_log` / `spend_analytics` export); `FINANCE_AP` blocked `403` on `audit_log` export; `AUDITOR` permitted on `audit_log` export.
- `TestVendorFallbackAndApproverPOScoping` (`2` cases):
  - Organization-bound `SUPER_ADMIN` accessing `/vendor/` receives no vendor (or own-org only), never another organization's vendor.
  - Department-bound `DEPT_APPROVER` in `scope_purchase_orders_queryset` sees only own-department POs (whereas org-wide `department=None` sees org POs).

### 4.3 Clean Regression Suite Run (`13` Test Files)
```powershell
pytest tests/test_rbac_report_remediation.py tests/test_audit_workstream1_rbac_hardening.py tests/test_legal_manager_consolidated_bugfixes.py tests/test_stores_persistent_navigation.py tests/test_all_superadmin_and_admin_urls_and_buttons.py tests/test_requester_dashboard_bugfixes.py tests/test_invoices_bug005_bug007_validation.py tests/test_demo_5_invoice_3way_match.py tests/test_checkpoint75_day0_to_day75_suite.py tests/test_report_exports_all_formats.py tests/test_bugs_005_006_007.py tests/test_auditor_and_manager_audit_fixes.py tests/test_browser_navigation_and_signout_guard.py -q
```
Result: **`120 passed, 1 warning in 37.46s`** (0 failed, 0 skipped):
- Includes `test_audit_workstream1_rbac_hardening.py` (`6/6`), `test_legal_manager_consolidated_bugfixes.py` (`7/7`), `test_stores_persistent_navigation.py` (`5/5`), `test_all_superadmin_and_admin_urls_and_buttons.py` (`4/4`), `test_requester_dashboard_bugfixes.py` (`9/9`), `test_invoices_bug005_bug007_validation.py` (`13/13`), `test_demo_5_invoice_3way_match.py` (`1/1`), `test_checkpoint75_day0_to_day75_suite.py` (`3/3`), `test_report_exports_all_formats.py` (`1/1`), `test_bugs_005_006_007.py` (`3/3`), `test_auditor_and_manager_audit_fixes.py` (`7/7`), `test_browser_navigation_and_signout_guard.py` (`26/26`), and `test_rbac_report_remediation.py` (`35/35`).

### 4.4 Broader 21-File Multi-Module Run (Transparency on Pre-Existing Failures on `HEAD`)
A broader 21-file run executed across `212` tests produced **`201 passed, 11 failed, 19 warnings in 53.55s`**. Inspection of all 11 failure tracebacks confirmed they are **pre-existing on base commit `b7993fc`** in code untouched by this remediation:
- `test_legal_manager_complete_suite.py` (`2` failures): contract `DRAFT` amendment guard (`contracts/services.py:409`) and `/scorecards/` denying `LEGAL_MGR` (`scorecards/views.py:33`; `/approvals/inbox/` and `/reports/` both passed inside this test).
- `test_dashboard_slug_routing.py` (`1` failure): auditor login redirect `/audit/` vs expected `/audit/dashboard/`.
- `test_vendor_modules_separation.py` (`1` failure): `/api/v1/scorecards/` POST returned `400` instead of `405`.
- `test_proc_exec_reports.py` (`1` failure): `/reports/audit-trail/` raised `403` for `PROC_EXEC` (`reports/views.py:691`, pre-existing audit-trail restriction).
- `test_manager_approvals_desk.py` (`3` failures): `/api/v1/manager/approvals/` and `manager-approval-action-api` assertions.
- `test_bugs_016_017_018.py` (`1` failure): 404 template link check for `/dashboard/`.
- `test_org_isolation_dashboards_and_grn_dispatch.py` (`1` failure): `auditor_dashboard_hub` cross-org assertion.
- `test_multi_tenant_organization_isolation.py` (`1` failure): `/vendors/<id>/` `vendor_detail` cross-org assertion.

---

## 5. Modified & Added Files Inventory

| File | Change Summary |
|---|---|
| `src/apps/core/validators.py` | Added `parse_uuid_or_404(raw_id, label="Record")` helper |
| `src/apps/invoices/views.py` | UUID validation + org-scoped queryset enforcement across 9 invoice/exception/receipt detail & action views |
| `src/apps/contracts/views.py` | `parse_uuid_or_404` guard on `milestone_toggle_view` and `obligation_toggle_view` |
| `src/apps/scorecards/views.py` | `parse_uuid_or_404` guard on `scorecard_vendor_detail_view` |
| `src/apps/approvals/views.py` | Inbox allowlist (`403` on unauthorized roles), removed `SUPER_ADMIN` role-less default, org-scoped `FINANCE_AP`/Admin queries & POST lookup, `PROC_EXEC` POST block, hardened `delegation_view` |
| `src/apps/reports/views.py` | `_ROLE_REPORT_HUB_ALLOWLIST` + `_require_reports_hub_access` enforcing `403` for `REQUESTER`/`DEPT_APPROVER`/`VENDOR_USER` and per-role report/export allowlists |
| `src/apps/vendors/vendor_dashboard_views.py` | Org-scoped Super Admin vendor fallback using `scope_vendors_queryset` |
| `src/apps/orders/selectors.py` | Department-level PO scoping when `DEPT_APPROVER` has a `department_id` |
| `tests/test_rbac_report_remediation.py` | Added 35 parametrized regression tests covering every remediation above |
| `docs/bug-fixing/RBAC_REPORT_REMEDIATION_PROOF_OF_EVIDENCE.md` | This proof-of-evidence report |
