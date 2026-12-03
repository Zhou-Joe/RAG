from django.db import migrations, models
from django.utils import timezone


def queue_missing_descriptions(apps, schema_editor):
    db = schema_editor.connection.alias
    files = apps.get_model("kb", "SharePointFile").objects.using(db)
    docs = apps.get_model("kb", "Document").objects.using(db)
    docs.filter(pk__in=files.values("current_id"), status="completed", description="",
                description_state__in=("waiting", "failed")).update(description_state="queued", updated_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("kb", "0086_designed_tracker_sheets")]
    operations = [
        migrations.AddField(model_name="sharepointfile", name="excluded_name",
                            field=models.CharField(blank=True, default="", max_length=255, verbose_name="已从本库移除的文件")),
        migrations.RunPython(queue_missing_descriptions, migrations.RunPython.noop),
    ]
