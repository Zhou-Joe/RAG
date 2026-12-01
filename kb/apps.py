from django.apps import AppConfig


class KbConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "kb"

    def ready(self):
        from .chat_attachments import register_cleanup_signals
        register_cleanup_signals()
        from django.db.models.signals import post_delete, post_save, post_migrate, pre_migrate
        from .models import Document
        from .search_trigrams import configure_trigrams
        pre_migrate.connect(configure_trigrams, sender=self, dispatch_uid="prepare_original_line_search")
        post_migrate.connect(configure_trigrams, sender=self, dispatch_uid="configure_original_line_search")
        from .document_search import document_saved
        post_save.connect(document_saved, sender=Document, dispatch_uid="index_original_lines")
        from .tracker_items import source_removed
        post_delete.connect(source_removed, sender=Document, dispatch_uid="tracker_item_source_removed")
        post_delete.connect(_remove_outline, sender=Document, dispatch_uid="document_outline_removed")
        post_delete.connect(_remove_synced_file, sender=Document, dispatch_uid="sharepoint_original_removed")


def _remove_outline(sender, instance, using, **kwargs):
    from django.db import transaction
    from .document_outline import discard_index
    transaction.on_commit(lambda pk=instance.pk: discard_index(pk), using=using, robust=True)

def _remove_synced_file(sender, instance, using, **kwargs):
    stored = instance.file
    if not stored or not stored.name.startswith("documents/sharepoint/"):
        return
    from django.db import transaction
    from .pipeline import doc_image_dir
    import shutil

    doc_images = doc_image_dir(instance.pk)

    def remove_files():
        stored.storage.delete(stored.name)
        shutil.rmtree(doc_images, ignore_errors=True)
    transaction.on_commit(remove_files, using=using, robust=True)
