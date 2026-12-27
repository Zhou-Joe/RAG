from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("kb", "0126_document_cleanup_outbox")]
    operations = [
        migrations.AddField(
            model_name="chatautomation", name="inline",
            field=models.BooleanField(default=False, db_default=False),
        ),
        migrations.AddField(
            model_name="connectordraft", name="report_only",
            field=models.BooleanField(default=False, db_default=False),
        ),
    ]
