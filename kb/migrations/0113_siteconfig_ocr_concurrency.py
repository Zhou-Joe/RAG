from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("kb", "0112_smart_archive")]

    operations = [
        migrations.AddField(
            model_name="siteconfig",
            name="ocr_concurrency",
            field=models.PositiveSmallIntegerField("OCR 并发请求数", blank=True, null=True),
        ),
    ]
