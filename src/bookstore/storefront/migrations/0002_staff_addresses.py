"""Staff made before accounts moved to allauth sign in with an address allauth has not seen. The owner made
those accounts for those addresses, so each is recorded as verified: with mandatory verification, staff
would otherwise be stopped at the door by a confirmation email. New staff get the same from a signal
(``storefront.accounts.staff_address_verified``)."""

from django.conf import settings
from django.db import migrations


def verify_staff(apps, schema_editor):
    User = apps.get_model(*settings.AUTH_USER_MODEL.split("."))
    EmailAddress = apps.get_model("account", "EmailAddress")
    for user in User.objects.filter(is_staff=True).exclude(email=""):
        found = EmailAddress.objects.filter(user=user, email__iexact=user.email).first()
        if found is None:
            EmailAddress.objects.create(user=user, email=user.email, verified=True,
                                        primary=not EmailAddress.objects.filter(user=user, primary=True).exists())
        elif not found.verified:
            found.verified = True
            found.save(update_fields=["verified"])


class Migration(migrations.Migration):
    dependencies = [
        ("storefront", "0001_initial"),
        ("account", "0009_emailaddress_unique_primary_email"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [migrations.RunPython(verify_staff, migrations.RunPython.noop)]
