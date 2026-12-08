from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("kb", "0097_tracker_references")]
    operations = [
        migrations.AddField(model_name="document", name="resume_status",
                            field=models.CharField(max_length=20, blank=True, default="")),
        migrations.AddField(model_name="document", name="description_template",
                            field=models.CharField(max_length=1000, blank=True, default="")),
        migrations.AddField(model_name="sharepointfile", name="paused", field=models.BooleanField(default=False)),
        migrations.AddField(model_name="feedrecord", name="paused", field=models.BooleanField(default=False)),
        migrations.AlterField(model_name="document", name="status", field=models.CharField(
            "状态", max_length=20, default="pending", choices=[("pending","待处理"),("ocr","OCR 中"),("indexing","向量化中"),
            ("completed","已完成"),("failed","失败"),("superseded","历史版本"),("disabled","已停用")])),
    ]
