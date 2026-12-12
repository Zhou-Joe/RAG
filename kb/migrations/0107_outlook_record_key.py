from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("kb", "0106_trackerdetail")]
    operations = [
        migrations.AddField(
            model_name="trackeritem",
            name="outlook_key",
            field=models.CharField(editable=False, max_length=64, null=True),
        ),
        migrations.AddConstraint(
            model_name="trackeritem",
            constraint=models.UniqueConstraint(
                fields=("tracker", "outlook_key"), condition=models.Q(outlook_key__isnull=False),
                name="unique_outlook_tracker_item"),
        ),
    ]
