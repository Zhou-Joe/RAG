from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

# The fixed columns of the first register, and the label each one becomes.
LABELS = {"location": "施工地点", "period": "项目进行时间", "summary": "阶段与范围",
          "contractors": "施工方", "suppliers": "材料供应商"}


def move(apps, schema_editor):
    """What the first register kept in fixed columns becomes labelled fields before the columns go."""
    alias = schema_editor.connection.alias
    for project in apps.get_model("kb", "ArchiveProject").objects.using(alias).iterator():
        fields = {label: getattr(project, key) for key, label in LABELS.items() if getattr(project, key)}
        locked = [LABELS.get(key, key) for key in (project.locked if isinstance(project.locked, list) else [])]
        project.fields, project.locked = fields, locked
        project.save(using=alias, update_fields=["fields", "locked"])


def check_rollback(apps, schema_editor):
    """Refuse before changing the schema if 0115 cannot represent a value."""
    alias = schema_editor.connection.alias
    if apps.get_model("kb", "ArchivePolicy").objects.using(alias).exclude(notes=[]).exists():
        raise IrreversibleError("Save and clear project recognition notes before reverting to 0115.")
    limits = {"施工地点": 300, "项目进行时间": 120, "阶段与范围": 600}
    labels = set(LABELS.values())
    for row in apps.get_model("kb", "ArchiveProject").objects.using(alias).iterator():
        if (not isinstance(row.fields, dict) or not isinstance(row.locked, list)
                or any(key not in labels | {"code", "name"} for key in row.locked)
                or any(label not in labels or label in limits and (
                    not isinstance(value, str) or len(value) > limits[label])
                    for label, value in row.fields.items())):
            raise IrreversibleError(f"Project {row.pk} has fields that cannot be represented in 0115.")


def restore(apps, schema_editor):
    alias = schema_editor.connection.alias
    keys = {label: key for key, label in LABELS.items()}
    for row in apps.get_model("kb", "ArchiveProject").objects.using(alias).iterator():
        for label, value in row.fields.items():
            setattr(row, keys[label], value)
        row.locked = [keys.get(label, label) for label in row.locked]
        row.save(using=alias, update_fields=[*LABELS, "locked"])


class Migration(migrations.Migration):
    dependencies = [("kb", "0115_archiveproject_contractors")]

    operations = [
        migrations.AddField(model_name="archivepolicy", name="notes", field=models.JSONField(blank=True, default=list)),
        migrations.AddField(model_name="archiveproject", name="fields", field=models.JSONField(blank=True, default=dict)),
        migrations.RunPython(move, restore),
        migrations.RemoveField(model_name="archiveproject", name="contractors"),
        migrations.RemoveField(model_name="archiveproject", name="location"),
        migrations.RemoveField(model_name="archiveproject", name="period"),
        migrations.RemoveField(model_name="archiveproject", name="summary"),
        migrations.RemoveField(model_name="archiveproject", name="suppliers"),
        migrations.RunPython(migrations.RunPython.noop, check_rollback),
    ]
