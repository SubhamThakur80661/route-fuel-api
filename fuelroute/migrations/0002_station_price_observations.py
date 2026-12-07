from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("fuelroute", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="station",
            name="price_observations",
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="station",
            name="price_min",
            field=models.DecimalField(
                blank=True, decimal_places=4, max_digits=8, null=True),
        ),
        migrations.AddField(
            model_name="station",
            name="price_max",
            field=models.DecimalField(
                blank=True, decimal_places=4, max_digits=8, null=True),
        ),
    ]
