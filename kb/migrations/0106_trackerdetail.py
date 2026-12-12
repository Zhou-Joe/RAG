"""Maintain the visible detail projection in the same statement as the raw values.

Extraction, confirmation, cell edits and imports all use conditional and/or bulk writes.
Project only approved values (never proposed_values). The reader checks parent status.
"""
from django.db import migrations, models
import django.db.models.deletion

INSERT_DETAILS = """
    INSERT INTO kb_trackerdetail (row_id, label, position, "values")
    SELECT NEW.id, c.key, item.key, json_patch((
        SELECT json_group_object(child.key, child.value)
        FROM json_each(item.value) child
        WHERE child.key IN (
            SELECT json_extract(col.value, '$.label') FROM json_each(spec.value, '$.fields') col
        )
    ), (
        SELECT json_group_object(parent.key, parent.value)
        FROM json_each(NEW."values") parent
        WHERE parent.key IN (
            SELECT json_extract(f.value, '$.label') FROM json_each(t.fields) f
            WHERE coalesce(json_extract(f.value, '$.type'), '') != 'subtable'
        )
    ))
    FROM kb_kbtracker t, json_each(t.fields) spec,
         json_each(NEW."values") c,
         json_each(CASE WHEN json_valid(c.value) THEN
                   CASE WHEN json_type(c.value) = 'array' THEN c.value ELSE '[]' END
                   ELSE '[]' END) item
    WHERE t.id = NEW.tracker_id AND json_extract(spec.value, '$.type') = 'subtable'
        AND c.key = json_extract(spec.value, '$.label') AND item.type = 'object'
        AND NOT EXISTS (
            SELECT 1 FROM json_each(CASE WHEN json_valid(c.value) THEN c.value ELSE '[]' END) r
            WHERE CASE WHEN r.type != 'object' THEN 1 ELSE
                NOT EXISTS (SELECT 1 FROM json_each(r.value) v, json_each(spec.value,'$.fields') col
                            WHERE v.key = json_extract(col.value,'$.label'))
                OR EXISTS (SELECT 1 FROM json_each(r.value) v WHERE v.type IN ('object','array'))
                END
        );
"""


def trigger(name, action, cleanup=""):
    return f"""
    CREATE TRIGGER {name} AFTER {action} ON kb_trackerrow
    WHEN {('EXISTS(SELECT 1 FROM kb_trackerdetail WHERE row_id = NEW.id) OR ' if cleanup else '')}
        EXISTS(SELECT 1 FROM kb_kbtracker WHERE id = NEW.tracker_id AND fields LIKE '%"subtable"%')
    BEGIN
        {cleanup}
        {INSERT_DETAILS}
    END
    """


class Migration(migrations.Migration):
    dependencies = [('kb', '0105_chatautomation')]
    operations = [
        migrations.CreateModel(
            name="TrackerDetail",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("label", models.CharField(max_length=40)),
                ("position", models.PositiveIntegerField()),
                ("values", models.JSONField(default=dict)),
                ("row", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="details", to="kb.trackerrow")),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("row", "label", "position"), name="unique_tracker_detail")]},
        ),
        migrations.RunSQL(
            sql=[trigger("tracker_detail_insert", "INSERT"),
                 trigger("tracker_detail_update", 'UPDATE OF "values", tracker_id',
                         'DELETE FROM kb_trackerdetail WHERE row_id = NEW.id;')],
            reverse_sql=["DROP TRIGGER IF EXISTS tracker_detail_update", "DROP TRIGGER IF EXISTS tracker_detail_insert"],
        ),
    ]
