from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("kb", "0099_personal_kb_groups"), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(name="TableViewPreference", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("source_key", models.CharField(max_length=200)), ("timestamp_field", models.TextField()),
            ("kb", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to="kb.knowledgebase")),
            ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
        ], options={"constraints": [
            models.UniqueConstraint(fields=("user", "kb", "source_key"), name="unique_table_view_time")]}),
    ]
