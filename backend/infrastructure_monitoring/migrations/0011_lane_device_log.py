from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("infrastructure_monitoring", "0010_lane_device_many"),
    ]

    operations = [
        migrations.CreateModel(
            name="LaneDeviceLog",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("logged_at", models.DateTimeField(db_index=True)),
                ("source", models.CharField(default="panel", max_length=16)),
                ("level", models.CharField(default="info", max_length=16)),
                ("message", models.CharField(max_length=400)),
                ("detail", models.TextField(blank=True, default="")),
                ("fingerprint", models.CharField(max_length=64)),
                (
                    "device",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="logs",
                        to="infrastructure_monitoring.lanedevice",
                    ),
                ),
            ],
            options={"ordering": ["-logged_at", "-id"]},
        ),
        migrations.AddConstraint(
            model_name="lanedevicelog",
            constraint=models.UniqueConstraint(fields=("device", "fingerprint"), name="uniq_lane_device_log"),
        ),
    ]
