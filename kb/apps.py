from django.apps import AppConfig


class KbConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "kb"

    def ready(self):
        from django.db.backends.signals import connection_created
        connection_created.connect(_register_tracker_aggregate, dispatch_uid="kb_tracker_sheet_last")
        from .chat_attachments import register_cleanup_signals
        register_cleanup_signals()
        from django.db.models.signals import post_delete, post_save, post_migrate, pre_delete, pre_migrate
        from .models import ArchiveRecord, Document, KnowledgeBase
        from .archive_tracker import source_deleting
        pre_delete.connect(source_deleting, sender=ArchiveRecord, dispatch_uid="archive_project_source_deleting")
        from .search_trigrams import configure_trigrams
        pre_migrate.connect(configure_trigrams, sender=self, dispatch_uid="prepare_original_line_search")
        post_migrate.connect(configure_trigrams, sender=self, dispatch_uid="configure_original_line_search")
        from .document_search import document_saved
        post_save.connect(document_saved, sender=Document, dispatch_uid="index_original_lines")
        from .tracker_items import source_removed
        post_delete.connect(source_removed, sender=Document, dispatch_uid="tracker_item_source_removed")
        post_delete.connect(_remove_outline, sender=Document, dispatch_uid="document_outline_removed")
        pre_delete.connect(_remove_synced_file, sender=Document, dispatch_uid="sharepoint_original_removed")
        post_delete.connect(_remove_folder_vectors, sender=KnowledgeBase, dispatch_uid="folder_vectors_removed")


def _register_tracker_aggregate(sender, connection, **kwargs):
    if connection.vendor == "sqlite":
        from .tracker_sheet_grid import LastValue
        connection.connection.create_aggregate("tracker_sheet_last", 3, LastValue)


def _remove_folder_vectors(sender, instance, using, **kwargs):
    from django.db import transaction
    from .folder_vectors import discard
    if instance.is_folder:
        transaction.on_commit(lambda parent=instance.pk: discard(parent), using=using, robust=True)
    elif instance.parent_id:
        from .models import DocumentCleanup
        if DocumentCleanup.objects.using(using).filter(
                kb_slug=instance.slug, parent_id=instance.parent_id,
                empty_child=True, completed_at__isnull=True).exists():
            return  # Already scheduled in the durable deletion transaction.
        transaction.on_commit(lambda parent=instance.parent_id, slug=instance.slug: discard(parent, slug),
                              using=using, robust=True)


def _remove_outline(sender, instance, using, **kwargs):
    from django.db import transaction
    from .document_outline import discard_index
    transaction.on_commit(lambda pk=instance.pk: discard_index(pk), using=using, robust=True)

def _remove_synced_file(sender, instance, using, **kwargs):
    stored = instance.file
    if not stored or not stored.name.startswith("documents/sharepoint/"):
        return
    # A cascade can bypass sharepoint_sync._discard. Never delete a shared
    # original unconditionally, or race the outbox with a second callback.
    from .document_cleanup import schedule
    from .models import DocumentCleanup
    if not DocumentCleanup.objects.using(using).filter(pk=instance.pk).exists():
        schedule(instance, shared_name=instance.kb.documents.filter(
            original_name=instance.original_name).exclude(pk=instance.pk).exists())
