import uuid

from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("kb", "0107_outlook_record_key"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="PersonalMCPConnection",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("name", models.CharField(max_length=80)),
                ("url", models.URLField(max_length=2000)),
                ("encrypted_token", models.TextField(blank=True)),
                ("allowed_tools", models.JSONField(default=list)),
                ("allow_private", models.BooleanField(default=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("user", models.ForeignKey(on_delete=models.CASCADE, related_name="mcp_connections",
                                           to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "constraints": [models.UniqueConstraint(fields=("user", "name"), name="unique_personal_mcp_name")],
            },
        ),
        migrations.AddField(
            model_name="connectordraft",
            name="mcp_connection_id",
            field=models.UUIDField(blank=True, editable=False, null=True),
        ),
    ]
