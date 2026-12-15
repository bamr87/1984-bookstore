"""How the OpenAPI document describes this shop's API keys and session sign-in."""

from drf_spectacular.extensions import OpenApiAuthenticationExtension


class ApiKeyScheme(OpenApiAuthenticationExtension):
    target_class = "bookstore.accounts.auth.ApiKeyAuthentication"
    name = ["apiKeyBearer", "apiKeyHeader"]

    def get_security_definition(self, auto_schema):
        return [
            {"type": "http", "scheme": "bearer", "bearerFormat": "bk_<prefix>_<secret>",
             "description": "An API key from `bookstore apikey issue`, as `Authorization: Bearer bk_…`"},
            {"type": "apiKey", "in": "header", "name": "X-API-Key", "description": "The same key in the X-API-Key header"},
        ]
