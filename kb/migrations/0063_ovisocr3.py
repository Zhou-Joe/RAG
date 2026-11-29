"""Move parser settings/presets to the configured OvisOCR3 API."""
from django.db import migrations, models


def _presets(apps, schema_editor, *, reverse=False):
    Preset = apps.get_model("kb", "ConfigPreset")
    source, target = ("ocr", "mineru") if reverse else ("mineru", "ocr")
    mapping = {f"{source}_api_base": f"{target}_api_base", f"{source}_api_key": f"{target}_api_key"}
    for preset in Preset.objects.using(schema_editor.connection.alias).all().iterator():
        data = preset.data
        if isinstance(data, dict):
            data = {mapping.get(key, key): value for key, value in data.items()}
        category = target if preset.category == source else preset.category
        if data != preset.data or category != preset.category:
            preset.data, preset.category = data, category
            preset.save(using=schema_editor.connection.alias, update_fields=["data", "category"])


def forward(apps, schema_editor):
    _presets(apps, schema_editor)


def backward(apps, schema_editor):
    _presets(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [("kb", "0062_knowledgebase_shared_departments")]

    operations = [
        migrations.RenameField("siteconfig", "mineru_api_base", "ocr_api_base"),
        migrations.RenameField("siteconfig", "mineru_api_key", "ocr_api_key"),
        migrations.RenameField("siteconfig", "active_preset_mineru", "active_preset_ocr"),
        migrations.AddField("siteconfig", "ocr_model", models.CharField(
            "OvisOCR3 模型", max_length=200, blank=True, default="")),
        migrations.RemoveField("siteconfig", "mineru_backend"),
        migrations.RemoveField("siteconfig", "mineru_lang"),
        migrations.AlterField("siteconfig", "ocr_api_base", models.CharField(
            "OvisOCR3 API Base", max_length=255, blank=True, default="")),
        migrations.AlterField("siteconfig", "ocr_api_key", models.CharField(
            "OvisOCR3 API Key", max_length=255, blank=True, default="")),
        migrations.AlterField("configpreset", "category", models.CharField(
            "分类", max_length=20, default="llm", choices=[
                ("llm", "LLM"), ("embedding", "向量模型"), ("retrieval", "检索参数"),
                ("ocr", "OvisOCR3"), ("rerank", "重排序"),
            ])),
        migrations.RunPython(forward, backward),
    ]
