from django.db import migrations, models


PLAN_CHOICES = [
    ("trial", "Trial"),
    ("monthly", "Monthly"),
    ("yearly", "Yearly"),
    ("test5", "5-minute test"),
]


class Migration(migrations.Migration):

    dependencies = [
        ("licensing", "0004_registration_trial_reset_at"),
    ]

    operations = [
        migrations.AlterField(
            model_name="registration",
            name="plan",
            field=models.CharField(
                choices=PLAN_CHOICES, default="trial", max_length=16
            ),
        ),
        migrations.AlterField(
            model_name="licensekey",
            name="plan",
            field=models.CharField(
                choices=PLAN_CHOICES, default="monthly", max_length=16
            ),
        ),
        migrations.AlterField(
            model_name="payment",
            name="plan",
            field=models.CharField(
                choices=PLAN_CHOICES, max_length=16
            ),
        ),
    ]
