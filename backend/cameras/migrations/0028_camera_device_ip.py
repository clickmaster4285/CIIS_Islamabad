from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("cameras", "0027_gpu_load_guard"),
    ]

    operations = [
        migrations.AddField(
            model_name="camera",
            name="device_ip",
            field=models.CharField(
                blank=True,
                db_index=True,
                default="",
                help_text=(
                    "IP of the camera behind this NVR channel (read from the NVR). "
                    "One physical camera may be added only once, even when several NVRs record it."
                ),
                max_length=45,
            ),
        ),
    ]
