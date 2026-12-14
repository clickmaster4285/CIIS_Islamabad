import config.field_crypto
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("infrastructure_monitoring", "0008_encrypt_snmp_community_rtsp_url"),
    ]

    operations = [
        migrations.CreateModel(
            name="LaneDevice",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("role", models.CharField(choices=[("face_entry", "Facial access control"), ("walkthrough", "Walk-through gate"), ("turnstile_face", "Turnstile face machine")], max_length=32, unique=True)),
                ("name", models.CharField(max_length=120)),
                ("ip_address", models.GenericIPAddressField(blank=True, null=True)),
                ("port", models.PositiveIntegerField(default=80)),
                ("username", models.CharField(blank=True, default="", max_length=128)),
                ("password", config.field_crypto.EncryptedCharField(blank=True, default="", max_length=256)),
                ("is_active", models.BooleanField(default=True)),
                ("last_test_ok", models.BooleanField(blank=True, null=True)),
                ("last_test_at", models.DateTimeField(blank=True, null=True)),
                ("last_test_message", models.CharField(blank=True, default="", max_length=512)),
                ("device_summary", models.CharField(blank=True, default="", max_length=300)),
                ("last_face_sync_at", models.DateTimeField(blank=True, null=True)),
                ("last_face_sync_message", models.CharField(blank=True, default="", max_length=512)),
                ("last_alarm_check_at", models.DateTimeField(blank=True, null=True)),
                ("last_alarm_check_message", models.CharField(blank=True, default="", max_length=512)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={"ordering": ["role"]},
        ),
        migrations.CreateModel(
            name="LaneAlarm",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("alarmed_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("reason", models.CharField(max_length=400)),
                ("detail", models.TextField(blank=True, default="")),
                ("device", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="alarms", to="infrastructure_monitoring.lanedevice")),
            ],
            options={"ordering": ["-alarmed_at", "-id"]},
        ),
    ]
