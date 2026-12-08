from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("kb", "0096_llm_reasoning_effort"), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.AddField(model_name="kbtracker", name="reference_config",
                            field=models.JSONField("登记参考设置", default=dict, blank=True)),
        migrations.AddField(model_name="kbtracker", name="reference_user", field=models.ForeignKey(
            to=settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")),
        migrations.AddField(model_name="kbtracker", name="reference_version",
                            field=models.PositiveIntegerField(default=0)),
        migrations.AddField(model_name="trackersheetentry", name="reference_sources",
                            field=models.JSONField(default=dict, blank=True)),
        migrations.CreateModel(name="TrackerReferenceLink", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("tracker", models.ForeignKey(to="kb.kbtracker", on_delete=models.CASCADE, related_name="reference_links")),
            ("library", models.ForeignKey(to="kb.knowledgebase", on_delete=models.CASCADE, related_name="referencing_trackers")),
        ], options={"constraints":[models.UniqueConstraint(fields=("tracker", "library"), name="one_tracker_reference_library")]}),
    ]
