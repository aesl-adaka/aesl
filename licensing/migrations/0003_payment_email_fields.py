from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("licensing", "0002_alter_payment_status"),
    ]

    operations = [
        migrations.AddField(
            model_name="payment",
            name="email_sent",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="payment",
            name="email_error",
            field=models.TextField(blank=True),
        ),
    ]
