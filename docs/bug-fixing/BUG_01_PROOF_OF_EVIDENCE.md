# ProcureSphere 360 — Proof of Evidence (`BUG-01`)

## 1. Defect Summary

| Attribute | Value |
| :--- | :--- |
| **Defect ID** | `BUG-01` |
| **Severity** | High |
| **Source Report** | `ProcureSphere_UI_Testing_.xlsx` — Sheet `60 days testing`, Row `113` |
| **Test Case ID** | `TC-0111` |
| **Module / Screen** | `Administration` / `Approval Policy Engine — Admin` (`/superadmin/policies/`) |
| **Testing Category** | `Modals & Dialogs` (`Chrome, Edge, Firefox 1366x768, 390x844`) |
| **Reported Actual Result** | `'Add Policy' opens a blank dimmed overlay with no dialog or close control (at 1366x768, 390x844).` |
| **Screenshot Reference** | `screenshots/rerun/modals/SCR-014_chrome_1366x768_modal-container.jpg` |
| **Target Branch** | `feature-Pexecutive` |
| **Remediation Status** | Fixed & Verified (Django checks, pytest, ruff/black, and live headless Edge Playwright) |

---

## 2. Pre-Fix Diagnosis & Failure Proof

### 2.1 Why the UI Opened a Blank Dimmed Overlay
1. Clicking **Add Policy** (`#addNewPolicyBtn` in `templates/pages/dashboards/superadmin/policies.html:13`) triggers two concurrent actions:
   - Bootstrap immediately shows `#modal-container` and renders `.modal-backdrop.fade.show` (the dimmed black overlay), while `#modal-content-body` starts empty.
   - HTMX issues `GET /superadmin/policies/create/` -> `policy_create_view` (`src/apps/core/superadmin_views.py:2987`) -> `templates/pages/dashboards/superadmin/policy_form.html`.
2. **Historical Day-60 Crash (`c5ef549`, `36a745b`, `40f3053`):** HTML line-wrapping split Django block tags across newlines inside `policy_form.html` (e.g., `{% if\n is_edit %}` at line 179). Compiling `policy_form.html` from those revisions raises:
   ```text
   TemplateSyntaxError: Invalid block tag on line 180: 'else'. Did you forget to register or load this tag?
   ```
   HTMX ignores `5xx` responses by default (`templates/base.html` previously only allowed HTTP `400` swaps and had no fallback UI for `htmx:responseError` / `htmx:sendError`), leaving `#modal-content-body` at `height: 0` with no `.btn-close`. Combined with `data-bs-backdrop="static"` on the duplicate `#modal-container` in `policies.html`, the screen was trapped on an unclosable blank dimmed overlay.
3. **Observed Playwright Proof of `500` Empty-Overlay Symptom (Pre-Fix):**
   ```json
   {
     "modalShow": true,
     "modalDisplay": "block",
     "contentRect": { "x": 283, "y": 384, "width": 800, "height": 0 },
     "contentInnerHTML": "<!-- HTMX loaded content -->",
     "hasCloseBtn": false,
     "backdropShow": true,
     "backdropBg": "rgb(0, 0, 0)",
     "backdropOpacity": "0.5"
   }
   ```
4. **Residual Defects Remaining on `HEAD` (`0fa50b6`) Before This Fix:**
   Although `752bffa` fixed lines 179–184 and 208 in `policy_form.html`, direct inspection of `0fa50b6` confirmed three remaining flaws tied to `BUG-01`:
   - `policy_form.html:7-8` still split `{%\n else %}` across lines, causing `GET /superadmin/policies/create/` to render an empty `<h5 class="modal-title fw-bold text-dark mb-0"></h5>`.
   - `policy_form.html:66-166` still split 9 `{{\n form.<field>.errors.0 }}` validation error tags across newlines so Django could not evaluate them.
   - `policies.html:324-331` still declared a duplicate `#modal-container` / `#modal-content-body` (`modalCount: 2`) with `data-bs-backdrop="static"` inside `<main id="mainContentArea">`, and `base.html` had neither an initial loading `.btn-close` nor an HTMX `5xx`/network error fallback inside `#modal-content-body`.

---

## 3. Code Changes Applied (`BUG-01` Only)

1. **`templates/pages/dashboards/superadmin/policies.html`**
   - Removed the duplicate `#modal-container` / `#modal-content-body` block (`data-bs-backdrop="static"`) at the end of `{% block content %}` so the page uses the single global `#modal-container` in `templates/base.html`.
2. **`templates/pages/dashboards/superadmin/policy_form.html`**
   - Collapsed the split modal-title tag `{%\n else %}` onto a single line (`{% if is_edit %}Edit Approval Policy: {{ policy.name }}{% else %}Create Enterprise Approval Policy{% endif %}`) and added `ms-2 flex-shrink-0` on `.btn-close`.
   - Collapsed all 9 remaining split `{{\n form.<field>.errors.0 }}` Tab 1 error tags onto single lines (`name`, `currency`, `module`, `organization`, `department`, `cost_center`, `min_amount`, `max_amount`, `description`).
3. **`templates/base.html`**
   - Added `aria-hidden="true"` and default visible loading markup (header `"Loading..."`, `.btn-close`, and spinner body) inside `#modal-content-body` so opening `#modal-container` never displays a zero-height blank box without a close control.
   - Added `renderModalFallbackState(titleText, messageText, isError)` using safe DOM APIs (`document.createElement`, `textContent`, `replaceChildren`) wired to:
     - `htmx:responseError` (non-`401`/`403`) and `htmx:sendError` when targeting `#modal-content-body`, rendering an explicit error card (`"Unable to Load Dialog"`) with both header `.btn-close` and footer `Close` buttons.
     - `hidden.bs.modal` on `#modal-container` to reset `#modal-content-body` cleanly back to the loading header/spinner state.
4. **`tests/test_bug01_policy_modal_remediation.py`** *(new regression test file)*
   - `test_policies_page_has_single_modal_container_and_fallback_close_control`
   - `test_policy_templates_have_no_multiline_django_tags`
   - `test_policy_create_modal_renders_title_content_close_and_errors`
   - `test_policy_edit_modal_renders_title_without_raw_template_tags`
   - `test_policy_create_modal_blocks_non_superadmin`

---

## 4. Post-Fix Verification Evidence

### 4.1 Automated Regression & Related Suites (`pytest`)
Command executed after the final code edit:
```powershell
pytest tests/test_bug01_policy_modal_remediation.py tests/test_superadmin_user_management.py tests/test_enhanced_approval_policy_engine.py tests/test_all_forms_validation_and_errors.py tests/test_organization_input_validation.py tests/test_bug021_and_bug023.py::test_bug021_approval_policy_wizard_navigation_controls -v
```
Result: **`67 passed, 21 warnings in 20.11s`** (`tests/test_bug01_policy_modal_remediation.py`: 5/5 passed).
*(Note: In an earlier baseline run, the unrelated `tests/test_bug021_and_bug023.py::test_bug023_browser_navigation_guard_state_management` failed pre-existing against `static/js/app.js` and was excluded from the targeted run above.)*

### 4.2 Dedicated `BUG-01` Test Run
```powershell
pytest tests/test_bug01_policy_modal_remediation.py -v
```
Result: **`5 passed, 4 warnings in 18.36s`**.

### 4.3 Code Formatting, Linting & Django System Check
- `ruff check tests/test_bug01_policy_modal_remediation.py`: **`All checks passed!`**
- `black --check tests/test_bug01_policy_modal_remediation.py`: **`1 file would be left unchanged.`**
- `python manage.py check` (`DJANGO_SETTINGS_MODULE=config.settings.test`): **exit code `0`** (`1` pre-existing warning `axes.W006`).

### 4.4 Live Browser Verification (Headless Microsoft Edge via Playwright)
Tested against an ephemeral local `127.0.0.1` Django WSGI server (with real static CSS/JS served `200 OK`) as Super Admin clicking `#addNewPolicyBtn` at **`1366x768`** and **`390x844`**:

```json
{
  "1366x768": {
    "open_state": {
      "modalCount": 1,
      "bodyIdCount": 1,
      "parentTag": "BODY",
      "isOpen": true,
      "titleText": "Create Enterprise Approval Policy",
      "dialogHeight": 790.75,
      "dialogWidth": 800,
      "dialogRightFits": true,
      "closeBtnClickable": true,
      "centerInsideModal": true
    },
    "after_close": {
      "isOpen": false,
      "backdropCount": 0,
      "resetTitle": "Loading...",
      "hasCloseAfterReset": true
    },
    "fallback_state": {
      "isOpen": true,
      "titleText": "Unable to Load Dialog",
      "bodyHeight": 175,
      "hasHeaderCloseBtn": true,
      "hasFooterCloseBtn": true
    },
    "fallback_closed": true,
    "page_errs": []
  },
  "390x844": {
    "open_state": {
      "modalCount": 1,
      "bodyIdCount": 1,
      "parentTag": "BODY",
      "isOpen": true,
      "titleText": "Create Enterprise Approval Policy",
      "dialogHeight": 1267.1875,
      "dialogWidth": 374,
      "dialogRightFits": true,
      "closeBtnClickable": true,
      "centerInsideModal": true
    },
    "after_close": {
      "isOpen": false,
      "backdropCount": 0,
      "resetTitle": "Loading...",
      "hasCloseAfterReset": true
    },
    "fallback_state": {
      "isOpen": true,
      "titleText": "Unable to Load Dialog",
      "bodyHeight": 196,
      "hasHeaderCloseBtn": true,
      "hasFooterCloseBtn": true
    },
    "fallback_closed": true,
    "page_errs": []
  }
}
```

**Verified Outcomes:**
1. Only one `#modal-container` and one `#modal-content-body` exist in the DOM, attached directly under `BODY`.
2. Clicking **Add Policy** displays the full dialog with title `"Create Enterprise Approval Policy"`, form inputs inside the viewport width (`dialogRightFits: true`), and a clickable `.btn-close` control at both `1366x768` and `390x844`.
3. Closing via `.btn-close` dismisses `#modal-container` and `.modal-backdrop` completely (`backdropCount: 0`) and resets `#modal-content-body` to `"Loading..."` with a close button.
4. Under a simulated `HTTP 500` on `/superadmin/policies/create/`, the fallback handler renders `"Unable to Load Dialog"` with header and footer close controls (`fallback_closed: true`) instead of a blank dimmed overlay.
