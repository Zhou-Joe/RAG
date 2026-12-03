from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('kb', '0088_desktop_report_notices'),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name='trackerrow',
            name='unique_tracker_document_summary',
        ),
        migrations.AddField(
            model_name='document',
            name='pdf_report_map',
            field=models.JSONField(blank=True, default=dict, verbose_name='已识别的报告边界'),
        ),
        migrations.AddField(
            model_name='document',
            name='split_pdf_reports',
            field=models.BooleanField(default=False, verbose_name='PDF 按报告分别登记'),
        ),
        migrations.AddField(
            model_name='trackerrow',
            name='report_number',
            field=models.PositiveIntegerField(default=0, verbose_name='合订报告序号'),
        ),
        migrations.AddField(
            model_name='trackerrow',
            name='report_source',
            field=models.JSONField(blank=True, default=dict, verbose_name='报告原文范围'),
        ),
        migrations.AddField(
            model_name='trackersheetentry',
            name='report_source',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddConstraint(
            model_name='trackerrow',
            constraint=models.UniqueConstraint(condition=models.Q(('source_row__isnull', True)), fields=('tracker', 'document', 'report_number'), name='unique_tracker_document_report'),
        ),
    ]
