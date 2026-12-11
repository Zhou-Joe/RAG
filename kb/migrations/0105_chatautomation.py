import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("kb", "0104_backfill_tracker_counters")]
    operations = [
        migrations.AddField(
            model_name="connectordraft", name="collect_then_deliver",
            field=models.BooleanField(default=False, db_default=False),
        ),
        migrations.CreateModel(
            name="ChatAutomation",
            fields=[
                ("answer", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                 primary_key=True, serialize=False, to="kb.message")),
                ("kind", models.CharField(max_length=16)),
                ("design", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL,
                 related_name="+", to="kb.digestdesigndraft")),
                ("draft", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL,
                 related_name="+", to="kb.connectordraft")),
            ],
        ),
    ]
