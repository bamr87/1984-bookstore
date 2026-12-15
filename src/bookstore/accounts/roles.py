"""The staff roles, kept in step with their permissions after every ``migrate``.

- **Owner**: everything, including people and keys.
- **Manager**: the catalog, stock, orders, refunds, the market, the library and the channels; can read people.
- **Clerk**: the till: reads the catalog and stock, makes orders and takes payments; no refunds, no deletes.
- **Cataloguer**: intake and the catalog: scans, review, books, copies, the library; reads orders.
"""

from __future__ import annotations

from django.contrib.auth.models import Group, Permission

ALL = "*"
SHOP_APPS = ("catalog", "inventory", "sales", "intake", "enrich", "market", "library", "channels", "storefront", "core")


def _perms(app_actions: dict[str, tuple[str, ...]]) -> list[Permission]:
    chosen = []
    for perm in Permission.objects.select_related("content_type"):
        actions = app_actions.get(perm.content_type.app_label, ())
        action = perm.codename.split("_", 1)[0]
        if ALL in actions or action in actions:
            chosen.append(perm)
    return chosen


def role_permissions() -> dict[str, list[Permission]]:
    return {
        "Owner": list(Permission.objects.all()),
        "Manager": _perms({**{app: (ALL,) for app in SHOP_APPS}, "accounts": ("view",), "auth": ("view",)}),
        "Clerk": _perms({"catalog": ("view",), "inventory": ("view", "change"), "sales": ("view", "add", "change"), "market": ("view",),
                         "library": ("view",), "intake": ("view",)}),
        "Cataloguer": _perms({"catalog": ("view", "add", "change"), "inventory": ("view", "add", "change"), "intake": (ALL,),
                              "enrich": (ALL,), "library": (ALL,), "market": ("view", "add", "change"), "sales": ("view",)}),
    }


def sync_roles(**_: object) -> None:
    """Create the role groups and set their permissions (a ``post_migrate`` receiver; safe to run again)."""
    for name, perms in role_permissions().items():
        group, _created = Group.objects.get_or_create(name=name)
        group.permissions.set(perms)
