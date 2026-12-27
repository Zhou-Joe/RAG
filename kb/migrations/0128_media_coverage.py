from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("kb", "0127_chatautomation_inline")]
    # Django rebuilds SQLite tables when adding non-null fields or dropping
    # indexed ones. That would remove the search and tracker triggers and
    # copy every document body. All three defaults here are SQLite constants.
    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    [
                        'ALTER TABLE "kb_document" ADD COLUMN "media_revision" integer unsigned '
                        'DEFAULT 0 NOT NULL CHECK ("media_revision" >= 0)',
                        """ALTER TABLE "kb_document" ADD COLUMN "media_coverage" text """
                        """DEFAULT '{}' NOT NULL CHECK (JSON_VALID("media_coverage"))""",
                        'ALTER TABLE "kb_document" ADD COLUMN "media_retry_at" datetime NULL',
                        'CREATE INDEX "kb_document_media_retry_at_7907efde" ON "kb_document" ("media_retry_at")',
                    ],
                    reverse_sql=[
                        'DROP INDEX "kb_document_media_retry_at_7907efde"',
                        'ALTER TABLE "kb_document" DROP COLUMN "media_retry_at"',
                        'ALTER TABLE "kb_document" DROP COLUMN "media_coverage"',
                        'ALTER TABLE "kb_document" DROP COLUMN "media_revision"',
                    ],
                ),
            ],
            state_operations=[
                migrations.AddField(model_name="document", name="media_revision",
                                    field=models.PositiveIntegerField(default=0, db_default=0)),
                migrations.AddField(model_name="document", name="media_coverage",
                                    field=models.JSONField(default=dict, blank=True, db_default={})),
                migrations.AddField(model_name="document", name="media_retry_at",
                                    field=models.DateTimeField(null=True, blank=True, db_index=True)),
            ],
        )
    ]
