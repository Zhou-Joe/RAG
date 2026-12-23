from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("kb", "0114_archive_registry")]

    operations = [
        migrations.AddField(model_name="archiveproject", name="contractors",
                            field=models.JSONField(blank=True, default=list)),
    ]
