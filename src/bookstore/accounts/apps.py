from django.apps import AppConfig


class AccountsConfig(AppConfig):
    name = "bookstore.accounts"
    label = "accounts"
    verbose_name = "Accounts: staff, customers and API keys"

    def ready(self) -> None:
        from django.db.models.signals import post_migrate

        from .roles import sync_roles

        post_migrate.connect(sync_roles, sender=self, dispatch_uid="bookstore-sync-roles")
