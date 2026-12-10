import pathlib
import re

import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse

from apps.accounts.models import Role, User


@pytest.mark.django_db
class TestZAPSecurityHardening:
    """Regression coverage for OWASP ZAP findings and hardening remediation."""

    def test_csp_hardened_directives_and_no_https_img_wildcard(self):
        client = Client()
        for path in ("/", "/login/", "/admin/login/"):
            resp = client.get(path)
            assert resp.status_code == 200
            csp = resp.headers.get("Content-Security-Policy", "")
            assert "default-src 'self'" in csp
            assert "base-uri 'self'" in csp
            assert "form-action 'self'" in csp
            assert "frame-ancestors 'none'" in csp
            assert "object-src 'none'" in csp
            assert "'unsafe-eval'" not in csp
            assert "img-src 'self' data: blob:" in csp
            assert "img-src 'self' data: https:" not in csp
            assert "https://unpkg.com" not in csp
            assert "https://cdn.jsdelivr.net" not in csp
            assert "https://cdnjs.cloudflare.com" not in csp

    def test_swagger_docs_csp_allows_swagger_cdn_with_hardened_fallbacks(self):
        client = Client()
        resp = client.get("/api/docs/")
        assert resp.status_code == 200
        csp = resp.headers.get("Content-Security-Policy", "")
        assert "base-uri 'self'" in csp
        assert "form-action 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "object-src 'none'" in csp
        assert "https://cdn.jsdelivr.net" in csp
        assert "img-src 'self' data: https:;" not in csp

    def test_static_assets_do_not_emit_wildcard_cors(self):
        assert settings.WHITENOISE_ALLOW_ALL_ORIGINS is False
        assert settings.CORS_ALLOW_ALL_ORIGINS is False

        client = Client()
        resp = client.get("/static/icons/favicon-32x32.webp")
        assert resp.status_code == 200
        assert resp.headers.get("Access-Control-Allow-Origin") != "*"

    def test_cookies_enforce_secure_flag_over_https_proxy_and_httponly_session(self):
        assert settings.SESSION_COOKIE_HTTPONLY is True
        assert hasattr(settings, "CSRF_COOKIE_SECURE")

        role = Role.objects.get_or_create(code=Role.REQUESTER, defaults={"name": "Requester"})[0]
        User.objects.create_user(
            email="zap.cookie.user@example.com",
            password="StrongPassword!123",
            role=role,
        )

        client = Client()
        login_get = client.get("/login/", HTTP_X_FORWARDED_PROTO="https")
        assert login_get.status_code == 200
        assert "csrftoken" in login_get.cookies
        assert bool(login_get.cookies["csrftoken"]["secure"]) is True
        assert login_get.cookies["csrftoken"]["samesite"] == "Lax"

        login_post = client.post(
            "/login/",
            {"email": "zap.cookie.user@example.com", "password": "StrongPassword!123"},
            HTTP_X_FORWARDED_PROTO="https",
        )
        assert login_post.status_code in (200, 302)
        assert "sessionid" in login_post.cookies
        assert bool(login_post.cookies["sessionid"]["secure"]) is True
        assert bool(login_post.cookies["sessionid"]["httponly"]) is True

        logout_resp = client.get("/logout/?reason=signed_out", HTTP_X_FORWARDED_PROTO="https")
        assert logout_resp.status_code == 302
        assert bool(logout_resp.cookies["ps360_just_logged_out"]["secure"]) is True

    def test_public_and_portal_templates_self_host_js_and_css_assets(self):
        client = Client()
        for url in ("/", "/login/", "/faq/"):
            html = client.get(url).content.decode("utf-8", errors="ignore")
            assert "https://unpkg.com" not in html
            assert "https://cdn.jsdelivr.net" not in html
            assert "https://cdnjs.cloudflare.com" not in html

        role = Role.objects.get_or_create(code=Role.SUPER_ADMIN, defaults={"name": "Super Admin"})[
            0
        ]
        sa = User.objects.create_user(
            email="zap.sa@example.com",
            password="StrongPassword!123",
            role=role,
            is_staff=True,
            is_superuser=True,
        )
        client.force_login(sa)
        for url in ("/accounts/change-password/", "/admin/"):
            html = client.get(url).content.decode("utf-8", errors="ignore")
            assert "https://unpkg.com" not in html
            assert "https://cdn.jsdelivr.net" not in html
            assert "https://cdnjs.cloudflare.com" not in html

        required_vendor_files = [
            "static/vendor/htmx/htmx-2.0.3.min.js",
            "static/vendor/htmx/htmx-1.9.10.min.js",
            "static/vendor/bootstrap/bootstrap.min.css",
            "static/vendor/bootstrap/bootstrap.bundle.min.js",
            "static/vendor/bootstrap-icons/bootstrap-icons.min.css",
            "static/vendor/bootstrap-icons/fonts/bootstrap-icons.woff2",
            "static/vendor/chartjs/chart.umd.min.js",
            "static/vendor/fontawesome/css/all.min.css",
            "static/vendor/fontawesome/webfonts/fa-solid-900.woff2",
        ]
        for rel_path in required_vendor_files:
            assert pathlib.Path(rel_path).is_file(), f"Missing self-hosted vendor file: {rel_path}"

    def test_contact_form_uses_post_method_and_rejects_get(self):
        client = Client()
        home_html = client.get("/").content.decode("utf-8", errors="ignore")
        form_match = re.search(r'<form[^>]*id="contact-form"[^>]*>', home_html, re.S)
        assert form_match is not None
        form_tag = form_match.group(0)
        assert 'method="post"' in form_tag.lower()
        assert 'action="/htmx/contact/"' in form_tag

        assert client.get(reverse("contact_submit")).status_code == 405

        err_html = client.post(
            reverse("contact_submit"),
            {"name": "123", "email": "bad", "country_code": "+91", "phone": "1", "message": "x"},
        ).content.decode("utf-8", errors="ignore")
        err_match = re.search(r'<form[^>]*id="contact-form"[^>]*>', err_html, re.S)
        assert err_match is not None
        assert 'method="post"' in err_match.group(0).lower()
        assert 'action="/htmx/contact/"' in err_match.group(0)

        ok_html = client.post(
            reverse("contact_submit"),
            {
                "name": "Priya Sharma",
                "email": "priya.sharma@example.com",
                "country_code": "+91",
                "phone": "9876543210",
                "message": "Requesting procurement platform enterprise demo.",
            },
        ).content.decode("utf-8", errors="ignore")
        assert 'method="post"' in ok_html.lower()
        assert 'action="/htmx/contact/"' in ok_html

    def test_login_next_parameter_sanitized_in_template_and_redirect(self):
        role = Role.objects.get_or_create(code=Role.REQUESTER, defaults={"name": "Requester"})[0]
        User.objects.create_user(
            email="zap.next.user@example.com",
            password="StrongPassword!123",
            role=role,
        )
        client = Client()

        for malicious_next in ("javascript:alert(1)", "https://evil.com/phish", "//evil.com"):
            get_resp = client.get("/login/", {"next": malicious_next})
            assert get_resp.status_code == 200
            html = get_resp.content.decode("utf-8", errors="ignore")
            assert 'action="/login/"' in html
            assert malicious_next not in html

            post_resp = client.post(
                f"/login/?next={malicious_next}",
                {"email": "zap.next.user@example.com", "password": "StrongPassword!123"},
            )
            assert post_resp.status_code == 302
            assert "evil.com" not in post_resp.url
            assert not post_resp.url.startswith("javascript:")
            client.logout()

        safe_get = client.get("/login/", {"next": "/approvals/"})
        assert safe_get.status_code == 200
        assert 'action="/login/?next=%2Fapprovals%2F"' in safe_get.content.decode(
            "utf-8", errors="ignore"
        )

    def test_admin_login_next_parameter_html_escaped_and_no_open_redirect(self):
        role = Role.objects.get_or_create(code=Role.SUPER_ADMIN, defaults={"name": "Super Admin"})[
            0
        ]
        User.objects.create_user(
            email="zap.admin.next@example.com",
            password="StrongPassword!123",
            role=role,
            is_staff=True,
            is_superuser=True,
        )
        client = Client()

        xss_payload = 'javascript:alert(1)"<b>'
        get_resp = client.get("/admin/login/", {"next": xss_payload})
        assert get_resp.status_code == 200
        html = get_resp.content.decode("utf-8", errors="ignore")
        assert xss_payload not in html
        assert "<b>" not in html
        assert '<input type="hidden" name="next" value="">' in html

        for bad_next in ("https://evil.com/phish", "//evil.com", "javascript:alert(1)"):
            post_resp = client.post(
                f"/admin/login/?next={bad_next}",
                {"username": "zap.admin.next@example.com", "password": "StrongPassword!123"},
            )
            assert post_resp.status_code == 302
            assert "evil.com" not in post_resp.url
            assert not post_resp.url.startswith("javascript:")
            client.logout()
