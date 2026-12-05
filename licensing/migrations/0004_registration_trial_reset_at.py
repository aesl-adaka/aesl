from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("licensing", "0003_payment_email_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="registration",
            name="trial_reset_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
