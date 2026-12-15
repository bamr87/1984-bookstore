from django.apps import AppConfig


class AccountsConfig(AppConfig):
    name = "bookstore.accounts"
    label = "accounts"
    verbose_name = "Accounts: staff, customers and API keys"

    def ready(self) -> None:
        # Django makes each app's permissions as that app's post_migrate fires, in INSTALLED_APPS order, and
        # fires it only for apps with models; the roles are synced on the last of those, when every
        # permission exists.
        from django.apps import apps
        from django.db.models.signals import post_migrate

        from . import schema  # noqa: F401 - registers the API key scheme with drf-spectacular
        from .roles import sync_roles

        last = [config for config in apps.get_app_configs() if config.models_module is not None][-1]
        post_migrate.connect(sync_roles, sender=last, dispatch_uid="bookstore-sync-roles")
