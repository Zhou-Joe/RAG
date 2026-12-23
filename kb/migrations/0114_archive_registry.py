from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("kb", "0113_siteconfig_ocr_concurrency")]

    operations = [
        migrations.AddField(model_name="archivepolicy", name="registry", field=models.BooleanField(default=False)),
        migrations.AddField(model_name="archiveproject", name="code",
                            field=models.CharField(blank=True, default="", max_length=80)),
        migrations.AddField(model_name="archiveproject", name="location",
                            field=models.CharField(blank=True, default="", max_length=300)),
        migrations.AddField(model_name="archiveproject", name="period",
                            field=models.CharField(blank=True, default="", max_length=120)),
        migrations.AddField(model_name="archiveproject", name="summary",
                            field=models.CharField(blank=True, default="", max_length=600)),
        migrations.AddField(model_name="archiveproject", name="suppliers", field=models.JSONField(blank=True, default=list)),
        migrations.AddField(model_name="archiveproject", name="aliases", field=models.JSONField(blank=True, default=list)),
        migrations.AddField(model_name="archiveproject", name="locked", field=models.JSONField(blank=True, default=list)),
    ]
