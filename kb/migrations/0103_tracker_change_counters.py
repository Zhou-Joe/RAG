from django.db import migrations, models

from kb.tracker_counters import MARK, MARKED, NAMES, TRIGGERS


class Migration(migrations.Migration):

    dependencies = [
        # One trigger watches the department table.
        ('accounts', '0007_personal_teams_workflow'),
        ('kb', '0102_tracker_row_order_indexes'),
    ]

    operations = [
        migrations.CreateModel(
            name='trackerchange',
            fields=[
                ('name', models.CharField(max_length=24, primary_key=True, serialize=False)),
                ('version', models.BigIntegerField(default=0)),
            ],
        ),
        # One statement per trigger: the SQLite driver runs one statement at a time.
        migrations.RunSQL(
            sql=[statement for _, statement in TRIGGERS] + [MARKED],
            reverse_sql=[f'DROP TRIGGER IF EXISTS {name}' for name in NAMES] + [f"DELETE FROM kb_trackerchange WHERE name = '{MARK}'"],
        ),
    ]
