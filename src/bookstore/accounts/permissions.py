"""Who may call what. The staff API needs a staff account (a role's permissions narrow it further where a
view says so); the public storefront API is open and rate-limited."""

from __future__ import annotations

from rest_framework.permissions import BasePermission


class IsStaff(BasePermission):
    def has_permission(self, request, view) -> bool:
        user = request.user
        return bool(user and user.is_authenticated and user.is_active and user.is_staff)


class HasPerm(BasePermission):
    """``permission_classes = [HasPerm.of("sales.add_order")]``: staff with that permission (owners have all)."""

    perm = ""

    @classmethod
    def of(cls, perm: str) -> type["HasPerm"]:
        return type(f"HasPerm_{perm.replace('.', '_')}", (cls,), {"perm": perm})

    def has_permission(self, request, view) -> bool:
        user = request.user
        return bool(user and user.is_authenticated and user.is_staff and user.has_perm(self.perm))


class Public(BasePermission):
    def has_permission(self, request, view) -> bool:
        return True
