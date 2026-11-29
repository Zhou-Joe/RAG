import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("kb", "0073_personal_memory_embeddings")]

    operations = [
        migrations.AddField(
            model_name="conversation",
            name="scope_kind",
            field=models.CharField(max_length=6, blank=True, default="", choices=[("kb", "知识库"), ("record", "记录")]),
        ),
        migrations.AddField(
            model_name="conversation",
            name="scope_row",
            field=models.ForeignKey(to="kb.trackerrow", null=True, blank=True,
                                    related_name="+", on_delete=django.db.models.deletion.SET_NULL),
        ),
    ]
