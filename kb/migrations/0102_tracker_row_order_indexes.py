from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('kb', '0101_tracker_instruction_without_limit'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='trackerrow',
            index=models.Index(fields=['tracker', 'status', 'event_at', 'document', 'item'], name='tracker_row_order_event'),
        ),
        migrations.AddIndex(
            model_name='trackerrow',
            index=models.Index(fields=['tracker', 'status', 'updated_at', 'document', 'item'], name='tracker_row_order_updated'),
        ),
    ]
