"""Accounts on allauth: customers sign up and sign in by email (verified before the first sign-in); staff
sign in at the same door and, with ``BOOKSTORE_STAFF_MFA``, need an authenticator app.

- ``AccountAdapter`` sends staff to the workbench after signing in and customers to their account page.
- ``staff_address_verified`` counts a staff account's own address as verified: the owner made the account
  (``bookstore staff add``) for that address, and staff must not be locked out by a confirmation email.
- ``StaffMfaMiddleware`` sends a signed-in staff member without an authenticator to set one up before the
  workbench, the admin or the API (by session) will open. API keys are not sessions and are not affected.
"""

from __future__ import annotations

from allauth.account.adapter import DefaultAccountAdapter
from django.http import HttpRequest, HttpResponseRedirect
from django.urls import reverse
from django.utils.http import urlencode

from ..conf import current
from ..core.errors import error_response

GUARDED = ("/staff/", "/admin/", "/api/")


class AccountAdapter(DefaultAccountAdapter):
    def get_login_redirect_url(self, request: HttpRequest) -> str:
        user = request.user
        return "/staff/" if user.is_authenticated and user.is_staff else reverse("storefront:account")


def staff_address_verified(sender, instance, **kwargs) -> None:
    """``post_save`` on users: a staff account's address is verified and primary."""
    if not (instance.is_staff and instance.email):
        return
    from allauth.account.models import EmailAddress

    found = EmailAddress.objects.filter(user=instance, email__iexact=instance.email).first()
    if found is None:
        EmailAddress.objects.create(user=instance, email=instance.email, verified=True,
                                    primary=not EmailAddress.objects.filter(user=instance, primary=True).exists())
    elif not found.verified:
        found.verified = True
        found.save(update_fields=["verified"])


def needs_authenticator(user) -> bool:
    from allauth.mfa.models import Authenticator
    from allauth.mfa.utils import is_mfa_enabled

    return bool(user.is_authenticated and user.is_active and user.is_staff and not is_mfa_enabled(user, [Authenticator.Type.TOTP]))


class StaffMfaMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        if current().staff_mfa and request.path.startswith(GUARDED) and needs_authenticator(request.user):
            if request.path.startswith("/api/"):
                return error_response(403, "auth.mfa_required", "set up two-factor authentication at /accounts/2fa/ first")
            return HttpResponseRedirect(f"{reverse('mfa_activate_totp')}?{urlencode({'next': request.get_full_path()})}")
        return self.get_response(request)
