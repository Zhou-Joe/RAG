from django.db import migrations


def concise(apps, schema_editor):
    """Rows filed before values were kept short get the same rules once. What a manager typed is left alone."""
    from kb.register_text import clean_fields
    alias = schema_editor.connection.alias
    for project in apps.get_model("kb", "ArchiveProject").objects.using(alias).iterator():
        fields = project.fields if isinstance(project.fields, dict) else {}
        typed = set(project.locked if isinstance(project.locked, list) else [])
        kept = {}
        for label, value in fields.items():
            if label in typed:
                kept[label] = value
            else:
                kept.update(clean_fields({label: value}))
        if kept != fields:
            project.fields = kept
            project.save(using=alias, update_fields=["fields"])


class Migration(migrations.Migration):
    dependencies = [("kb", "0117_archive_project_sources")]

    operations = [migrations.RunPython(concise, migrations.RunPython.noop)]
