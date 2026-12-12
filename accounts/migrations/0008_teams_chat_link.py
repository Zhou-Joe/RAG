import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0007_personal_teams_workflow'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='TeamsChatLink',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('tenant_id', models.UUIDField()),
                ('app_id', models.UUIDField()),
                ('object_id', models.UUIDField(null=True)),
                ('code_digest', models.CharField(max_length=64, null=True, unique=True)),
                ('expires_at', models.DateTimeField(null=True)),
                ('linked_at', models.DateTimeField(null=True)),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('tenant_id', 'app_id', 'user'), name='unique_teams_chat_user'), models.UniqueConstraint(fields=('tenant_id', 'app_id', 'object_id'), name='unique_teams_chat_identity'), models.CheckConstraint(condition=models.Q(models.Q(('code_digest__isnull', False), ('expires_at__isnull', False), ('linked_at__isnull', True), ('object_id__isnull', True)), models.Q(('code_digest__isnull', True), ('expires_at__isnull', True), ('linked_at__isnull', False), ('object_id__isnull', False)), _connector='OR'), name='teams_chat_pending_or_linked')],
            },
        ),
    ]
