from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("infrastructure_monitoring", "0012_lane_device_attendance_use"),
    ]

    operations = [
        migrations.AlterField(
            model_name="lanedevice",
            name="attendance_use",
            field=models.CharField(
                choices=[
                    ("check_in", "Check-in"),
                    ("check_out", "Check-out"),
                    ("premises_entry", "Office premises entry"),
                    ("premises_exit", "Left the office"),
                    ("none", "Not used for attendance"),
                ],
                default="none",
                max_length=16,
            ),
        ),
    ]
