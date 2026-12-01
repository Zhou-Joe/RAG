import re

from django.db import OperationalError, migrations, models
import django.db.models.deletion


def historical_lines(pk, name, body):
    # Frozen snapshot of the original-line representation at migration 0082.
    yield pk, 0, name, name.lower() if body else "", ""
    section = ""
    for number, raw in enumerate(body.split("\n"), 1):
        clean = re.sub(r"<[^>]+>", "", raw).strip()
        if not clean:
            continue
        heading = re.match(r"^#+\s+(.*)$", raw)
        if heading:
            section = re.sub(r"<[^>]+>", "", heading[1]).strip()
        yield pk, number, clean, "" if heading else clean.lower(), section


def populate(apps, schema_editor):
    connection = schema_editor.connection
    documents = apps.get_model("kb", "Document").objects.using(connection.alias)
    with connection.cursor() as cursor:
        for pk, name, body in (documents.filter(status="completed").order_by()
                               .values_list("pk", "original_name", "md_content").iterator(chunk_size=1)):
            cursor.executemany(
                "INSERT INTO kb_documentsearchline (document_id,number,text,folded,section) VALUES (%s,%s,%s,%s,%s)",
                historical_lines(pk.hex, name, body),
            )

        cursor.execute("""
            CREATE TRIGGER kb_search_invalidate AFTER UPDATE OF original_name, md_content ON kb_document
            WHEN NEW.original_name IS NOT OLD.original_name OR NEW.md_content IS NOT OLD.md_content
            BEGIN DELETE FROM kb_documentsearchline WHERE document_id=NEW.id; END
        """)


def uninstall(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for name in ("kb_search_invalidate", "kb_search_insert", "kb_search_delete"):
            cursor.execute("DROP TRIGGER IF EXISTS " + name)
        try:
            cursor.execute("DROP TABLE IF EXISTS kb_search_trigrams")
        except OperationalError as exc:
            if not any(reason in str(exc).lower() for reason in ("no such module", "tokenizer")):
                raise


class Migration(migrations.Migration):
    dependencies = [("kb", "0081_sharepoint_folder_sync")]
    operations = [
        migrations.CreateModel(
            name="DocumentSearchLine",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("number", models.PositiveIntegerField()),
                ("text", models.TextField()),
                ("folded", models.TextField()),
                ("section", models.TextField()),
                ("document", models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.CASCADE,
                                              related_name="search_lines", to="kb.document")),
            ],
            options={"constraints": [models.UniqueConstraint(fields=["document", "number"], name="kb_search_doc_line")]},
        ),
        migrations.RunPython(populate, uninstall),
    ]
