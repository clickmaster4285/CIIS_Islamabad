from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("cameras", "0025_camera_purposes_face_phone"),
    ]

    operations = [
        migrations.AddField(
            model_name="nvr",
            name="http_port",
            field=models.PositiveIntegerField(
                default=80,
                help_text="NVR web/API port (ISAPI / Dahua CGI) used to discover camera channels.",
            ),
        ),
    ]
