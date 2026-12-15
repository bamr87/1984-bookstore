from django.apps import AppConfig


class IntakeConfig(AppConfig):
    name = "bookstore.intake"
    label = "intake"
    verbose_name = "Intake: scans, matching and the review queue"
