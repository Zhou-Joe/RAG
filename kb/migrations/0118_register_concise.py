"""Keep the migration identity for installs that already ran the original 0118.

Shortening values is a presentation choice. Never rewrite stored project data
on upgrade. Values discarded by a previous release require a source or backup.
"""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("kb", "0117_archive_project_sources")]
    operations = []
