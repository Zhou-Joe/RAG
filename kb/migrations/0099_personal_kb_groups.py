from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("kb", "0098_document_controls"), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(
            name="KnowledgeBaseGroup",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=80)),
                ("revision", models.PositiveIntegerField(default=1)),
                ("libraries", models.ManyToManyField(blank=True, related_name="personal_groups", to="kb.knowledgebase")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="kb_groups",
                                           to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["name", "pk"], "constraints": [
                models.UniqueConstraint(fields=("user", "name"), name="unique_personal_kb_group")]},
        ),
    ]
