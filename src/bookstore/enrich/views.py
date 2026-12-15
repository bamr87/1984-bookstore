"""``/covers/<name>``: the front covers kept in ``BOOKSTORE_COVERS``, public like Open Library's own.

Only a cover's own file name (``{id}-{S|M|L}.jpg``) is served, and only from inside the folder, so no
path reaches anything else. A cover by id never changes, so it is cached for a year.
"""

from __future__ import annotations

from django.http import FileResponse, Http404, HttpRequest
from django.views.decorators.http import require_safe

from ..conf import current
from .covers import FILE_NAME

CACHE = "public, max-age=31536000, immutable"


@require_safe
def cover(request: HttpRequest, name: str) -> FileResponse:
    folder = current().covers_dir
    if folder is None or not FILE_NAME.fullmatch(name):
        raise Http404("no such cover")
    root = folder.resolve()
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise Http404("no such cover")
    response = FileResponse(path.open("rb"), content_type="image/jpeg")
    response["Cache-Control"] = CACHE
    return response
