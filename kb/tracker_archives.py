"""Read ZIP source documents into bounded temporary uploads before any database write."""
import stat
import unicodedata
import zipfile
import zlib
from contextlib import ExitStack, contextmanager
from pathlib import PurePosixPath, PureWindowsPath

from django.core.files.uploadedfile import TemporaryUploadedFile

from .document_formats import PPT_MAX_BYTES, PPT_SIZE_ERROR, PRESENTATION_TYPES

MAX_FILES = 100
MAX_BYTES = 256 * 1024 * 1024
LIMIT_MESSAGE = "每次上传的 ZIP 最多可包含 100 份材料，解压后合计最多 256 MiB。"
MANUAL_FILE_TYPES = {
    "pdf": "pdf", "md": "md", "markdown": "md", "txt": "txt",
    "csv": "csv", "tsv": "tsv", "xlsx": "xlsx", "xlsm": "xlsm",
    "docx": "docx", "eml": "eml", "msg": "msg",
    **{ext: ext for ext in PRESENTATION_TYPES},
    "jpg": "image", "jpeg": "image", "png": "image", "webp": "image",
}


def is_zip(file):
    return file.name.lower().endswith(".zip")


def _member_path(info):
    name = info.orig_filename
    if not info.flag_bits & 0x800 and not name.isascii():
        # Some Windows archivers use the system code page without the UTF-8 flag.
        raw = name.encode("cp437")
        for encoding in ("utf-8", "gb18030"):
            try:
                name = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
    path = PurePosixPath(unicodedata.normalize("NFC", name.replace("\\", "/")))
    if (not path.name or path.is_absolute() or PureWindowsPath(name).drive or ".." in path.parts
            or any(ord(ch) < 32 for ch in name)):
        raise ValueError("ZIP 中包含无效的文件路径。")
    return path


@contextmanager
def expanded_uploads(files):
    """Keep each package's boundaries. Never extract using an archive-controlled path."""
    batches = []
    total = count = 0
    with ExitStack() as stack:
        for file in files:
            if not is_zip(file):
                batches.append([file])
                continue
            if file.size > MAX_BYTES:
                raise ValueError(LIMIT_MESSAGE)
            members = []
            paths = set()
            try:
                # Bound the central directory before ZipFile builds its in-memory entry list.
                end = zipfile._EndRecData(file)
                if end is None:
                    raise zipfile.BadZipFile()
                if end[zipfile._ECD_SIZE] > 4 * 1024 * 1024 or end[zipfile._ECD_ENTRIES_TOTAL] > 2000:
                    raise ValueError(LIMIT_MESSAGE)
                with zipfile.ZipFile(file) as archive:
                    if len(archive.infolist()) > 2000:
                        raise ValueError(LIMIT_MESSAGE)
                    for info in archive.infolist():
                        if info.is_dir():
                            continue
                        path = _member_path(info)
                        if ("__MACOSX" in path.parts or path.name.startswith("._")
                                or path.name.lower() in {".ds_store", "thumbs.db", "desktop.ini"}):
                            continue
                        if (info.flag_bits & 1 or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG)
                                or path in paths):
                            raise ValueError("请使用未加密的 ZIP，内含普通文件且文件路径各不相同。")
                        extension = path.suffix[1:].lower()
                        if extension not in MANUAL_FILE_TYPES:
                            raise ValueError(f"ZIP 内含不支持的文件：{path.name}")
                        if extension in PRESENTATION_TYPES and info.file_size > PPT_MAX_BYTES:
                            raise ValueError(PPT_SIZE_ERROR)
                        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                            raise ValueError("无法读取 ZIP，请检查压缩包是否完整并使用标准 ZIP 压缩格式。")
                        count += 1
                        if count > MAX_FILES or total + info.file_size > MAX_BYTES:
                            raise ValueError(LIMIT_MESSAGE)
                        paths.add(path)
                        members.append((path, info))
                    if not members:
                        raise ValueError("ZIP 中没有可登记的文件。")
                    if total + sum(info.file_size for _, info in members) > MAX_BYTES:
                        raise ValueError(LIMIT_MESSAGE)
                    names = [path.name for path, _ in members]
                    batch = []
                    for path, info in members:
                        name = path.name if names.count(path.name) == 1 else " — ".join(path.parts)
                        upload = stack.enter_context(TemporaryUploadedFile(name, None, info.file_size, None))
                        with archive.open(info) as source:
                            while chunk := source.read(1024 * 1024):
                                total += len(chunk)
                                if total > MAX_BYTES:
                                    raise ValueError(LIMIT_MESSAGE)
                                upload.write(chunk)
                        upload.seek(0)
                        batch.append(upload)
                    batches.append(batch)
            except (zipfile.BadZipFile, NotImplementedError, EOFError, UnicodeError, zlib.error) as exc:
                raise ValueError("无法读取 ZIP，请检查压缩包是否完整并使用标准 ZIP 压缩格式。") from exc
        yield batches
