from django.db import migrations, models


def walkthrough_is_not_attendance(apps, schema_editor):
    LaneDevice = apps.get_model("infrastructure_monitoring", "LaneDevice")
    LaneDevice.objects.filter(role="walkthrough").update(attendance_use="none")


class Migration(migrations.Migration):

    dependencies = [
        ("infrastructure_monitoring", "0011_lane_device_log"),
    ]

    operations = [
        migrations.AddField(
            model_name="lanedevice",
            name="attendance_use",
            field=models.CharField(
                choices=[("check_in", "Check-in"), ("check_out", "Check-out"), ("none", "Not used for attendance")],
                default="check_in",
                max_length=16,
            ),
        ),
        migrations.RunPython(walkthrough_is_not_attendance, migrations.RunPython.noop),
    ]
