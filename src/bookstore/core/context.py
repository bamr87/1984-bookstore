from __future__ import annotations

from .. import NAME, SLUG, __version__
from ..conf import current


def shop(request) -> dict:
    settings = current()
    return {"SHOP_NAME": NAME, "SHOP_SLUG": SLUG, "APP_VERSION": __version__, "SITE_URL": settings.site_url, "CURRENCY": settings.currency}
