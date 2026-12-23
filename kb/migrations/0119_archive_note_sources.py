import django.db.models.deletion
from django.db import migrations, models
from django.db.models import Q


def backfill(apps, schema_editor):
    """Old notes can include facts from a register that has already been emptied."""
    alias = schema_editor.connection.alias
    policies = apps.get_model("kb", "ArchivePolicy").objects.using(alias)
    records = apps.get_model("kb", "ArchiveRecord").objects.using(alias)
    sources = apps.get_model("kb", "ArchiveProjectSource").objects.using(alias)
    NoteSource = apps.get_model("kb", "ArchiveNoteSource")
    for policy in policies.exclude(notes=[]).iterator():
        # Historical notes have no per-note metadata. Retain all possible contributors.
        ids = records.filter(Q(document__kb_id=policy.kb_id) | Q(document__kb__parent_id=policy.kb_id))
        prior = sources.filter(project__kb_id=policy.kb_id)
        contributors = ids.values_list("document_id", flat=True).union(prior.values_list("document_id", flat=True))
        batch = []
        for doc in contributors.iterator(chunk_size=500):
            batch.append(NoteSource(policy_id=policy.pk, document_id=doc))
            if len(batch) == 500:
                NoteSource.objects.using(alias).bulk_create(batch)
                batch.clear()
        NoteSource.objects.using(alias).bulk_create(batch)


class Migration(migrations.Migration):
    dependencies = [("kb", "0118_register_concise")]
    operations = [
        migrations.CreateModel(
            name="ArchiveNoteSource",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("document_id", models.UUIDField()),
                ("policy", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                             related_name="note_sources", to="kb.archivepolicy")),
            ],
            options={"constraints": [
                models.UniqueConstraint(fields=("policy", "document_id"), name="archive_note_source")
            ]},
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
