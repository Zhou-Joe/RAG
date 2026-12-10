from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('kb', '0103_tracker_change_counters')]

    operations = [
        migrations.RunSQL(
            [
                "INSERT OR IGNORE INTO kb_trackerchange (name, version) SELECT 't' || id, 1 FROM kb_kbtracker",
                "INSERT OR IGNORE INTO kb_trackerchange (name, version) SELECT 's' || id, 1 FROM kb_trackersheet",
            ],
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
