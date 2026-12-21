from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("commerce", "0019_quote_customer_name_snapshot"),
    ]

    operations = [
        migrations.AlterField(
            model_name="purchaseorder",
            name="created_by",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="purchase_orders_created", to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name="purchaseorder",
            name="system_prepared",
            field=models.BooleanField(default=False),
        ),
    ]
