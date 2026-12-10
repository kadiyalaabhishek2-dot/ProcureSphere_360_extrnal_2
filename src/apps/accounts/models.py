import uuid

from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.db import models
from django.db.models.functions import Lower


class Role(models.Model):
    """

    System RBAC Role (Super Admin, Requester, Dept Approver, Procurement Exec, etc.)

    """

    SUPER_ADMIN = "SUPER_ADMIN"

    REQUESTER = "REQUESTER"

    DEPT_APPROVER = "DEPT_APPROVER"

    PROC_EXEC = "PROC_EXEC"

    PROC_MGR = "PROC_MGR"
    PROCUREMENT_MANAGER = "PROC_MGR"

    FINANCE_AP = "FINANCE_AP"

    STORES_RECEIVER = "STORES_RECEIVER"

    LEGAL_MGR = "LEGAL_MGR"

    AUDITOR = "AUDITOR"

    VENDOR_USER = "VENDOR_USER"

    ROLE_CHOICES = [
        (SUPER_ADMIN, "Super Admin"),
        (REQUESTER, "Requester"),
        (DEPT_APPROVER, "Department Approver"),
        (PROC_EXEC, "Procurement Executive"),
        (PROC_MGR, "Procurement Manager"),
        (FINANCE_AP, "Finance / AP Specialist"),
        (STORES_RECEIVER, "Stores / Receiver"),
        (LEGAL_MGR, "Legal / Contract Manager"),
        (AUDITOR, "Compliance Auditor"),
        (VENDOR_USER, "Vendor Portal User"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    code = models.CharField(max_length=50, choices=ROLE_CHOICES, unique=True)

    name = models.CharField(max_length=100)

    description = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):

        return f"{self.name} ({self.code})"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        from django.core.cache import cache

        cache.delete(f"ps360:role_code:{self.id}")

    def delete(self, *args, **kwargs):
        role_id = self.id
        res = super().delete(*args, **kwargs)
        from django.core.cache import cache

        cache.delete(f"ps360:role_code:{role_id}")
        return res


class UserManager(BaseUserManager):
    """

    Custom user manager for User model where email is the unique identifier.

    """

    def create_user(self, email, password=None, **extra_fields):

        if not email:

            raise ValueError("The Email field must be set")

        email = self.normalize_email(email).strip().lower()

        user = self.model(email=email, username=email, **extra_fields)

        user.set_password(password)

        user.save(using=self._db)

        return user

    def create_superuser(self, email, password=None, **extra_fields):

        extra_fields.setdefault("is_staff", True)

        extra_fields.setdefault("is_superuser", True)

        return self.create_user(email, password, **extra_fields)


class User(AbstractUser):
    """

    Custom User model for ProcureSphere 360.

    Uses UUID primary key and links to primary Role and Department.

    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    email = models.EmailField(unique=True)

    phone_number = models.CharField(max_length=20, blank=True)

    role = models.ForeignKey(
        Role, on_delete=models.SET_NULL, null=True, blank=True, related_name="users"
    )

    # Scoping relations
    organization = models.ForeignKey(
        "organization.Organization",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="org_users",
        help_text="Organization to which this user belongs",
    )
    department = models.ForeignKey(
        "organization.Department",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="users",
    )

    cost_center = models.ForeignKey(
        "organization.CostCenter",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="requester_users",
        help_text="Designated cost center for Requester accounts",
    )

    vendor = models.ForeignKey(
        "vendors.Vendor",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="vendor_users",
        help_text="If user belongs to a vendor self-service account",
    )

    must_change_password = models.BooleanField(
        default=False,
        help_text="Designates whether this user must change their password on first login.",
    )
    last_welcome_email_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp of the most recent welcome email delivery.",
    )

    objects = UserManager()

    USERNAME_FIELD = "email"

    REQUIRED_FIELDS = []

    class Meta(AbstractUser.Meta):
        constraints = [
            models.UniqueConstraint(Lower("email"), name="accounts_user_email_ci_uniq"),
        ]

    def __str__(self):

        return f"{self.email} [{self.role.code if self.role else 'NO_ROLE'}]"

    @property
    def role_code(self):
        if not self.role_id:
            return None
        cached_rel = self._state.fields_cache.get("role")
        if cached_rel is not None:
            return cached_rel.code
        from django.core.cache import cache

        cache_key = f"ps360:role_code:{self.role_id}"
        code = cache.get(cache_key)
        if code is None:
            code = self.role.code if self.role else ""
            cache.set(cache_key, code, 300)
        return code or None

    @property
    def is_vendor(self):
        return self.role_code == Role.VENDOR_USER

    @property
    def effective_organization(self):
        if self.organization_id:
            return self.organization
        if self.department_id and self.department:
            return self.department.organization
        if self.cost_center_id and self.cost_center and self.cost_center.department:
            return self.cost_center.department.organization
        if hasattr(self, "_effective_org_fallback_cache"):
            return self._effective_org_fallback_cache

        resolved = None
        managed_cc_qs = getattr(self, "managed_cost_centers", None)
        if managed_cc_qs is not None:
            managed_cc = (
                managed_cc_qs.select_related("department__organization")
                .filter(department__isnull=False)
                .first()
            )
            if managed_cc and managed_cc.department:
                resolved = managed_cc.department.organization
        if resolved is None:
            admin_org = getattr(self, "administered_organizations", None)
            if admin_org:
                resolved = admin_org.first()
        if resolved is None:
            proc_org = getattr(self, "proc_managed_organizations", None)
            if proc_org:
                resolved = proc_org.first()
        if resolved is None:
            audited_org = getattr(self, "audited_organizations", None)
            if audited_org:
                resolved = audited_org.first()

        self._effective_org_fallback_cache = resolved
        return resolved

    def save(self, *args, **kwargs):
        if self.email:
            normalized_email = self.email.strip().lower()
            if self.username and self.username.lower() == normalized_email:
                self.username = normalized_email
            self.email = normalized_email
        # Platform Admin (is_superuser=True with NO organization) is the only account allowed staff/superuser access.
        # All organization-scoped users (including Organization Super Admins) must NEVER be staff or superuser.
        if (
            self.organization_id is not None
            or (self.role and self.role.code != Role.SUPER_ADMIN)
            or not self.is_superuser
        ):
            self.is_superuser = False
            self.is_staff = False

        # Requesters have Department & Cost Center. Department Approvers can be assigned a Department.
        # Cost centers are restricted to Requesters; non-department roles have department cleared.
        if self.role and self.role.code != Role.REQUESTER:
            if (
                not self.organization_id
                and self.department_id
                and hasattr(self.department, "organization")
            ):
                self.organization = self.department.organization
            if self.role.code != Role.DEPT_APPROVER:
                self.department = None
            self.cost_center = None

        if hasattr(self, "_effective_org_fallback_cache"):
            delattr(self, "_effective_org_fallback_cache")
        super().save(*args, **kwargs)
        from django.core.cache import cache

        cache.delete(f"ps360:auth_user:{self.id}")

    def delete(self, *args, **kwargs):
        user_id = self.id
        res = super().delete(*args, **kwargs)
        from django.core.cache import cache

        cache.delete(f"ps360:auth_user:{user_id}")
        return res
