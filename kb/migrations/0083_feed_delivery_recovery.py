from itertools import groupby
from operator import itemgetter

from django.db import migrations, models


def computed_fields(node, nested=False):
    if not isinstance(node, dict) or 'literal' in node:
        return
    paths = [node.get('field')]
    if node.get('op') == 'duration' and 'args' not in node:
        paths += [node.get('start'), node.get('end')]
    for path in paths:
        if not isinstance(path, str) or path in ('', '$root', '$records'):
            continue
        if path.startswith('$root.'):
            path = path[6:]
        elif nested:
            continue
        yield (path[1:].split('/', 1)[0].replace('~1', '/').replace('~0', '~')
               if path.startswith('/') else path.split('.', 1)[0])
    args = node.get('args', [])
    if isinstance(args, list):
        for index, value in enumerate(args):
            yield from computed_fields(value, nested or (node.get('op') in ('map', 'filter') and index == 1))
    yield from computed_fields(node.get('aggregate'), True)


def backfill_feed_fields(apps, schema_editor):
    Feed = apps.get_model('kb', 'KnowledgeFeed')
    Row = apps.get_model('kb', 'TrackerRow')
    Plan = apps.get_model('kb', 'FeedReportPlan')
    db = schema_editor.connection.alias
    plans = Plan.objects.using(db).exclude(feed_id=None).values_list('feed_id', 'spec', 'feed__kb__tracker__fields')
    for feed_id, spec, schema in plans.iterator():
        # An already-empty feed can still have an approved rule referencing its former fields.
        if not isinstance(spec, dict):
            continue
        definitions = [spec.get('range')]
        for name in ('columns', 'filters'):
            if isinstance(spec.get(name), list):
                definitions.extend(spec[name])
        fields = {item['field'] for item in definitions if isinstance(item, dict)
                  and isinstance(item.get('field'), str)}
        for item in definitions:
            if isinstance(item, dict):
                fields.update(computed_fields(item.get('computed')))
        # An old plan can mention a deleted/renamed field. Only reconstruct
        # fields that still exist in this library's registered tracker schema.
        registered = {item['label'] for item in (schema or [])
                      if isinstance(item, dict) and isinstance(item.get('label'), str)}
        fields &= registered
        if fields:
            Feed.objects.using(db).filter(pk=feed_id).update(report_fields=sorted(fields))
    rows = (Row.objects.using(db).exclude(feed_id=None).order_by('feed_id')
            .values_list('feed_id', 'values').iterator(chunk_size=500))
    for feed_id, items in groupby(rows, itemgetter(0)):
        feed = Feed.objects.using(db).filter(pk=feed_id)
        fields = set(feed.values_list('report_fields', flat=True).get())
        for _, values in items:
            if isinstance(values, dict):
                fields.update(values)
        feed.update(report_fields=sorted(fields))


class Migration(migrations.Migration):
    dependencies = [('kb', '0082_document_search_lines')]
    operations = [
        migrations.AddField(model_name='knowledgefeed', name='report_fields',
                            field=models.JSONField('已采集的报告字段', blank=True, default=list)),
        migrations.AddField(model_name='feedreportdelivery', name='plan_revision',
                            field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name='feedreportdelivery', name='processing_started_at',
                            field=models.DateTimeField(blank=True, null=True)),
        migrations.AddIndex(model_name='feedreportdelivery',
                            index=models.Index(fields=['status', 'scheduled_for'], name='report_delivery_queue')),
        migrations.RunPython(backfill_feed_fields, migrations.RunPython.noop),
    ]
