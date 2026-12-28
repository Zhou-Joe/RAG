"""Stream large KB uploads without keeping one open file per document."""
from contextlib import ExitStack
from functools import cached_property
from tempfile import NamedTemporaryFile

from django.conf import global_settings, settings
from django.core.exceptions import TooManyFilesSent
from django.core.files import File
from django.core.files.uploadedfile import UploadedFile
from django.core.files.uploadhandler import MemoryFileUploadHandler, StopFutureHandlers


class StagedUpload(UploadedFile):
    """Close the writer after each part. Request/ZIP cleanup removes the path."""

    def __init__(self, name, content_type=None, charset=None, *, staged_path=None):
        self._cleanup = ExitStack()
        if staged_path is not None:
            # A multi-request upload owns this path until the whole record commits.
            self._path = staged_path
            super().__init__(None, name, content_type, staged_path.stat().st_size, charset)
            return
        writer = self._cleanup.enter_context(NamedTemporaryFile(
            dir=settings.FILE_UPLOAD_TEMP_DIR, suffix=".upload", delete_on_close=False,
        ))
        self._path = writer.name
        super().__init__(writer, name, content_type, 0, charset)

    def finish(self, size):
        self.file.close()
        self.size = size
        return self

    def open_reader(self):
        return open(self._path, "rb")

    def read(self, size=-1):
        # The upload center also has a single-file structured import.
        if self.file is None or self.file.closed:
            self.file = self._cleanup.enter_context(self.open_reader())
        return self.file.read(size)

    def chunks(self, chunk_size=None):
        with self.open_reader() as reader:
            yield from File(reader).chunks(chunk_size)

    def close(self):
        self._cleanup.close()


class DocumentUploadHandler(MemoryFileUploadHandler):
    """Keep the normal memory/disk split and file count guard outside KB batches."""

    file_count = 0

    @cached_property
    def accepts_batch(self):
        match = getattr(self.request, "resolver_match", None)
        return (match is not None
                and match.view_name in {"kb:manage_list", "kb:manage_detail", "kb:desktop_record"}
                and getattr(getattr(self.request, "user", None), "is_authenticated", False))

    @cached_property
    def can_upload(self):
        # Only look up permissions when crossing the normal parser threshold.
        # The upload center supplies its destination in the multipart body, so
        # the view still checks the exact KB once parsing has finished.
        from .access import uploadable_kbs
        libraries = uploadable_kbs(self.request.user)
        slug = self.request.resolver_match.kwargs.get("slug")
        if slug:
            return libraries.filter(slug=slug).exists()
        return libraries.filter(parent=None).exists()

    def new_file(self, field_name, *args, **kwargs):
        batch = field_name == "file" and self.accepts_batch
        self.file_count += 1
        if self.file_count > global_settings.DATA_UPLOAD_MAX_NUMBER_FILES and not (batch and self.can_upload):
            raise TooManyFilesSent("Too many files in this request.")
        # Small requests are handled entirely by Django's memory handler.
        super().new_file(field_name, *args, **kwargs)
        if batch:
            self.file = StagedUpload(self.file_name, self.content_type, self.charset)
            raise StopFutureHandlers()

    def receive_data_chunk(self, raw_data, start):
        if isinstance(getattr(self, "file", None), StagedUpload):
            self.file.write(raw_data)
            return None
        return super().receive_data_chunk(raw_data, start)

    def file_complete(self, file_size):
        if isinstance(getattr(self, "file", None), StagedUpload):
            upload = self.file.finish(file_size)
            del self.file
            return upload
        return super().file_complete(file_size)

    def upload_interrupted(self):
        if isinstance(getattr(self, "file", None), StagedUpload):
            self.file.close()
