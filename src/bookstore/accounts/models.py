"""People who sign in: staff (``is_staff``, with a role group) and customers (everyone else), by email;
and API keys for machines (the MCP server, ocrmd's Send, scripts)."""

from __future__ import annotations

import hmac
import secrets

from django.conf import settings
from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.db import models
from django.utils import timezone
from django.utils.crypto import salted_hmac

# The staff roles, each a group with its permissions (migration 0002). A role is what a person does in the
# shop; is_superuser stays for the owner's own account.
ROLES = ("Owner", "Manager", "Clerk", "Cataloguer")


class UserManager(BaseUserManager):
    use_in_migrations = True

    def _create(self, email: str, password: str | None, **extra):
        if not email:
            raise ValueError("a user needs an email address")
        user = self.model(email=self.normalize_email(email).lower(), **extra)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email: str, password: str | None = None, **extra):
        extra.setdefault("is_staff", False)
        extra.setdefault("is_superuser", False)
        return self._create(email, password, **extra)

    def create_superuser(self, email: str, password: str | None = None, **extra):
        extra.update(is_staff=True, is_superuser=True)
        return self._create(email, password, **extra)


class User(AbstractUser):
    username = None
    email = models.EmailField("email address", unique=True)
    name = models.CharField(max_length=200, blank=True)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS: list[str] = []
    objects = UserManager()

    class Meta:
        db_table = "users"

    def __str__(self) -> str:
        return self.email

    @property
    def roles(self) -> list[str]:
        return sorted(self.groups.filter(name__in=ROLES).values_list("name", flat=True))


class ApiKey(models.Model):
    """A key acts as its user. Only a hash is kept: the key is shown once, when it is made. Its form,
    ``bk_<prefix>_<secret>``, lets the log redaction recognize it."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="api_keys")
    name = models.CharField(max_length=100)
    prefix = models.CharField(max_length=8, unique=True)
    digest = models.CharField(max_length=64)
    created_at = models.DateTimeField(default=timezone.now)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "api_keys"

    def __str__(self) -> str:
        return f"{self.name} (bk_{self.prefix}_…)"

    @staticmethod
    def hash(secret: str, server_key: str | None = None) -> str:
        """HMAC-SHA256 of the key's secret, keyed with the site's secret key. The secret is 256 random bits, so a
        fast hash is the right one (a slow password hash would only slow every API call); the server key means a
        copy of the database alone cannot be used to test guesses."""
        return salted_hmac("bookstore.accounts.ApiKey", secret, secret=server_key, algorithm="sha256").hexdigest()

    def matches(self, secret: str) -> bool:
        """Whether ``secret`` is this key's, under the current secret key or one it replaced (SECRET_KEY_FALLBACKS)."""
        keys = [settings.SECRET_KEY, *getattr(settings, "SECRET_KEY_FALLBACKS", [])]
        return any(hmac.compare_digest(self.digest, self.hash(secret, key)) for key in keys)

    @classmethod
    def issue(cls, user, name: str) -> tuple["ApiKey", str]:
        """Make a key; returns it and the full key text, which is never stored."""
        prefix = secrets.token_hex(4)
        secret = secrets.token_urlsafe(32)
        key = cls.objects.create(user=user, name=name, prefix=prefix, digest=cls.hash(secret))
        return key, f"bk_{prefix}_{secret}"

    @property
    def active(self) -> bool:
        return self.revoked_at is None
