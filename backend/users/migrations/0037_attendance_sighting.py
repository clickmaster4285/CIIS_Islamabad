from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0036_attendance_check_out_image"),
    ]

    operations = [
        migrations.CreateModel(
            name="AttendanceSighting",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("seen_at", models.DateTimeField(db_index=True)),
                ("source", models.CharField(default="access", max_length=16)),
                ("kind", models.CharField(default="entrance", max_length=16)),
                ("place", models.CharField(blank=True, default="", max_length=120)),
                ("image", models.ImageField(blank=True, null=True, upload_to="attendance/sightings/")),
                ("fingerprint", models.CharField(max_length=80, unique=True)),
                (
                    "staff",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="attendance_sightings",
                        to="users.staff",
                    ),
                ),
            ],
            options={"ordering": ["seen_at", "id"]},
        ),
    ]
