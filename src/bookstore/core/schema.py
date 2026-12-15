"""The OpenAPI schema generator. The API's views are functions that answer with plain dicts (the shapes
the old API had), so drf-spectacular cannot guess a serializer for them. Rather than drop them from the
document, an undeclared body is documented as a JSON object; a view that declares ``responses=`` or
``request=`` in ``@extend_schema`` keeps its own."""

from __future__ import annotations

from drf_spectacular.openapi import AutoSchema as BaseAutoSchema
from drf_spectacular.types import OpenApiTypes


class AutoSchema(BaseAutoSchema):
    def _undeclared(self) -> bool:
        view = self.view
        return not hasattr(view, "get_serializer") and not hasattr(view, "serializer_class")

    def get_request_serializer(self):
        if self._undeclared():
            return OpenApiTypes.OBJECT if self.method in ("POST", "PUT", "PATCH") else None
        return super().get_request_serializer()

    def get_response_serializers(self):
        if self._undeclared():
            return None if self.method == "DELETE" else OpenApiTypes.OBJECT
        return super().get_response_serializers()

    def get_operation_id(self):
        """``<view function>_<method>``: books_get, book_patch, copy_sell_post. Readable and stable, which
        matters to clients generated from the document."""
        name = getattr(self.view, "__name__", None) or type(self.view).__name__
        return f"{name}_{self.method.lower()}"
