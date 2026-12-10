import threading
import uuid

from django.contrib.sessions.middleware import SessionMiddleware

# Thread-local storage for request correlation context
_request_context = threading.local()

_STATELESS_EXEMPT_PREFIXES = (
    "/health",
    "/readyz",
    "/api/v1/health",
    "/static/",
    "/favicon.ico",
    "/robots.txt",
    "/sitemap.xml",
)


class StatelessSkipSessionMiddleware(SessionMiddleware):
    """Avoids loading or writing session rows on stateless liveness/static endpoints."""

    def process_request(self, request):
        if request.path.startswith(_STATELESS_EXEMPT_PREFIXES):
            request.session = self.SessionStore(None)
            return None
        return super().process_request(request)

    def process_response(self, request, response):
        if request.path.startswith(_STATELESS_EXEMPT_PREFIXES) or not hasattr(request, "session"):
            return response
        return super().process_response(request, response)


def get_current_request_id():
    return getattr(_request_context, "request_id", None)


def set_current_request_id(request_id):
    _request_context.request_id = request_id


def get_current_user():
    return getattr(_request_context, "user", None)


def set_current_user(user):
    _request_context.user = user


def get_client_ip():
    return getattr(_request_context, "client_ip", None)


def get_current_user_agent():
    return getattr(_request_context, "user_agent", "")


def set_client_ip(ip):
    _request_context.client_ip = ip


def clear_request_context():
    """Clears all thread-local request and correlation context."""
    _request_context.request_id = None
    _request_context.client_ip = None
    _request_context.user = None


class RequestIDMiddleware:
    """
    Middleware that assigns a unique UUID correlation ID (X-Request-ID) to every HTTP request.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        raw_request_id = request.headers.get("X-Request-ID")
        request_id = (
            raw_request_id.strip()
            if raw_request_id and raw_request_id.strip()
            else str(uuid.uuid4())
        )
        request.request_id = request_id
        _request_context.request_id = request_id

        # Determine client IP address
        x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
        if x_forwarded_for and x_forwarded_for.strip():
            ip = x_forwarded_for.split(",")[0].strip()
        else:
            ip = request.META.get("REMOTE_ADDR")
        _request_context.client_ip = ip
        _request_context.user_agent = request.META.get("HTTP_USER_AGENT", "")

        try:
            response = self.get_response(request)
        finally:
            # Never leak request context into later work on the same thread.
            _request_context.request_id = None
            _request_context.client_ip = None
            _request_context.user_agent = None
        response["X-Request-ID"] = request_id
        response["Server"] = "ProcureSphere360"
        return response


class ApiSlashMiddleware:
    """
    Appends trailing slash internally to /api/ requests so POST/PUT/PATCH/DELETE
    do not trigger Django's CommonMiddleware APPEND_SLASH RuntimeError 500.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (
            request.path_info.startswith("/api/")
            and not request.path_info.endswith("/")
            and not request.path_info.endswith((".json", ".yaml", ".yml", ".pdf", ".xlsx", ".csv"))
        ):
            request.path_info = request.path_info + "/"
        return self.get_response(request)


class AuditContextMiddleware:
    """
    Middleware that sets the current user in thread-local storage for audit tracking.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith(_STATELESS_EXEMPT_PREFIXES):
            _request_context.user = None
            return self.get_response(request)

        if hasattr(request, "user") and request.user.is_authenticated:
            _request_context.user = request.user
        else:
            _request_context.user = None

        try:
            return self.get_response(request)
        finally:
            _request_context.user = None


class SecurityHeadersMiddleware:
    """
    Middleware that enforces baseline security headers per PRD and AGENTS.md §12:
    Content-Security-Policy, Strict-Transport-Security, Permissions-Policy.
    """

    _SWAGGER_DOCS_PREFIXES = (
        "/api/docs",
        "/api/v1/docs",
        "/api/v1/schema",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        is_https = request.is_secure() or request.headers.get("X-Forwarded-Proto") == "https"
        if "Content-Security-Policy" not in response:
            xfo = (response.get("X-Frame-Options") or "").strip().upper()
            frame_ancestors = "'self'" if xfo == "SAMEORIGIN" else "'none'"
            is_swagger_docs = request.path.startswith(self._SWAGGER_DOCS_PREFIXES)
            if is_swagger_docs:
                # Swagger UI (drf-spectacular) loads swagger-ui-dist from cdn.jsdelivr.net
                # TODO(security): Remove 'unsafe-inline' and CDN allowance if swagger-ui-dist is self-hosted.
                response["Content-Security-Policy"] = (
                    "default-src 'self'; "
                    "base-uri 'self'; "
                    "form-action 'self'; "
                    f"frame-ancestors {frame_ancestors}; "
                    "object-src 'none'; "
                    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
                    "font-src 'self' https://cdn.jsdelivr.net https://fonts.gstatic.com data:; "
                    "img-src 'self' data: https://cdn.jsdelivr.net; "
                    "media-src 'self'; "
                    "connect-src 'self';"
                )
            else:
                # TODO(security): Remove 'unsafe-inline' from script-src/style-src once legacy inline
                # <script> blocks, on* attributes, and inline style attributes are migrated to nonces/classes.
                response["Content-Security-Policy"] = (
                    "default-src 'self'; "
                    "base-uri 'self'; "
                    "form-action 'self'; "
                    f"frame-ancestors {frame_ancestors}; "
                    "object-src 'none'; "
                    "script-src 'self' 'unsafe-inline'; "
                    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                    "font-src 'self' https://fonts.gstatic.com data:; "
                    "img-src 'self' data: blob:; "
                    "media-src 'self'; "
                    "connect-src 'self';"
                )
        if is_https and "Strict-Transport-Security" not in response:
            response["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if "Permissions-Policy" not in response:
            response["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"

        if "X-Content-Type-Options" not in response:
            response["X-Content-Type-Options"] = "nosniff"

        # Prevent browser/proxy caching for authenticated requests (DEF-RBAC-014)
        is_stateless_path = request.path.startswith(_STATELESS_EXEMPT_PREFIXES)
        user = None if is_stateless_path else getattr(request, "user", None)
        if user and user.is_authenticated:
            response["Cache-Control"] = "no-cache, no-store, must-revalidate, private"
            response["Pragma"] = "no-cache"
            response["Expires"] = "0"

        # Enforce Secure flag on sessionid, csrftoken, and all response cookies on HTTPS/TLS proxies
        if is_https and response.cookies:
            for cookie in response.cookies.values():
                cookie["secure"] = True

        # Prevent browser back/forward cache (bfcache) from restoring sensitive authenticated dashboards
        if not is_stateless_path and user and user.is_authenticated:
            response["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
            response["Pragma"] = "no-cache"
            response["Expires"] = "0"

        # Prevent DEBUG mode information leakage on 404 responses (DEF-006)
        if response.status_code == 404 and not request.path.startswith("/api/"):
            content = getattr(response, "content", b"")
            if (
                b"Page not found at" in content
                or b"DEBUG = True" in content
                or b"URLconf" in content
            ):
                from apps.core.views import custom_404_view

                return custom_404_view(request)

        return response


class VendorPortalIsolationMiddleware:
    """
    Strict boundary enforcement: blocks external Vendor Portal users from accessing
    internal staff portals, requisitions, contracts, orders, invoices, and reports (DEF-003).
    """

    BLOCKED_INTERNAL_PREFIXES = (
        "/requisitions",
        "/contracts",
        "/orders",
        "/purchase-orders",
        "/invoices",
        "/receipts",
        "/budgets",
        "/reports",
        "/approvals",
        "/superadmin",
        "/manager",
        "/audit",
        "/admin",
        "/api/v1/requisitions",
        "/api/v1/budgets",
        "/api/v1/reports",
        "/api/v1/audit",
        "/api/v1/manager",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith(_STATELESS_EXEMPT_PREFIXES):
            return self.get_response(request)
        user = getattr(request, "user", None)
        if user and user.is_authenticated and not user.is_superuser:
            from apps.accounts.models import Role

            role_code = getattr(user, "role_code", None)
            is_vendor = getattr(user, "is_vendor", False) or (role_code == Role.VENDOR_USER)

            if is_vendor:
                path = request.path.rstrip("/")
                for prefix in self.BLOCKED_INTERNAL_PREFIXES:
                    if path == prefix or path.startswith(prefix + "/"):
                        if request.path.startswith("/api/"):
                            from django.http import JsonResponse

                            return JsonResponse(
                                {
                                    "error": {
                                        "code": "FORBIDDEN",
                                        "message": "External vendors are strictly prohibited from accessing internal buyer endpoints.",
                                    }
                                },
                                status=403,
                            )
                        from django.core.exceptions import PermissionDenied

                        raise PermissionDenied(
                            "Vendors are restricted to the Vendor Portal (/vendor/)."
                        )

        return self.get_response(request)


class HtmxAuthInterceptorMiddleware:
    """
    Prevents HTMX requests from swapping full HTML login pages into partial or modal containers.
    If an HTMX request receives a redirect to login or an unauthenticated response,
    this converts it into a 200 response with the 'HX-Redirect' header so HTMX
    navigates the entire browser window cleanly.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        is_htmx = (
            request.headers.get("HX-Request") == "true"
            or request.META.get("HTTP_HX_REQUEST") == "true"
        )
        if is_htmx:
            location = response.get("Location", "")
            if response.status_code in (301, 302, 303, 307) and (
                "/login" in location or "accounts/login" in location
            ):
                from django.http import HttpResponse

                clean_loc = location if location else "/login/?session_expired=1"
                htmx_resp = HttpResponse(status=200)
                htmx_resp["HX-Redirect"] = clean_loc
                return htmx_resp

            if response.status_code in (401, 403):
                response["HX-Redirect"] = "/login/?session_expired=1"

        return response
