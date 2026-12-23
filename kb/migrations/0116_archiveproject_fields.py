from django.db import migrations, models

# The fixed columns of the first register, and the label each one becomes.
LABELS = {"location": "施工地点", "period": "项目进行时间", "summary": "阶段与范围",
          "contractors": "施工方", "suppliers": "材料供应商"}


def move(apps, schema_editor):
    """What the first register kept in fixed columns becomes labelled fields before the columns go."""
    for project in apps.get_model("kb", "ArchiveProject").objects.all().iterator():
        fields = {label: getattr(project, key) for key, label in LABELS.items() if getattr(project, key)}
        locked = [LABELS.get(key, key) for key in (project.locked if isinstance(project.locked, list) else [])]
        project.fields, project.locked = fields, locked
        project.save(update_fields=["fields", "locked"])


class Migration(migrations.Migration):
    dependencies = [("kb", "0115_archiveproject_contractors")]

    operations = [
        migrations.AddField(model_name="archivepolicy", name="notes", field=models.JSONField(blank=True, default=list)),
        migrations.AddField(model_name="archiveproject", name="fields", field=models.JSONField(blank=True, default=dict)),
        migrations.RunPython(move, migrations.RunPython.noop),
        migrations.RemoveField(model_name="archiveproject", name="contractors"),
        migrations.RemoveField(model_name="archiveproject", name="location"),
        migrations.RemoveField(model_name="archiveproject", name="period"),
        migrations.RemoveField(model_name="archiveproject", name="summary"),
        migrations.RemoveField(model_name="archiveproject", name="suppliers"),
    ]
