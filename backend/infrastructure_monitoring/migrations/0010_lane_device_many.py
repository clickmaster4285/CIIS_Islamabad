from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("infrastructure_monitoring", "0009_lane_devices"),
    ]

    operations = [
        migrations.AlterField(
            model_name="lanedevice",
            name="role",
            field=models.CharField(
                choices=[
                    ("face_entry", "Facial access control"),
                    ("walkthrough", "Walk-through gate"),
                    ("turnstile_face", "Turnstile face machine"),
                ],
                max_length=32,
            ),
        ),
        migrations.AlterModelOptions(
            name="lanedevice",
            options={"ordering": ["id"]},
        ),
    ]
