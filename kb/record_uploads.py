"""Resumable transport for one named record. Only the final request writes to the KB."""
import hashlib
import json
import logging
import re
import shutil
import time
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings
from django.core.files import locks

from . import tracker_items
from .db_retry import BUSY_MESSAGE
from .upload_handlers import StagedUpload

logger = logging.getLogger(__name__)
EXPIRES_AFTER = 24 * 60 * 60
INCOMPLETE = "部分文件尚未传完，请重试以继续上传。"


def _root():
    return Path(settings.DATA_DIR) / "record-uploads"


@contextmanager
def _locked(folder):
    # Keep a bounded set of stable lock files, separate from disposable upload data.
    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder.parent / (folder.name[:2] + ".lock")).open("a+b") as handle:
        if not locks.lock(handle, locks.LOCK_EX | locks.LOCK_NB):
            yield False
            return
        try:
            yield True
        finally:
            locks.unlock(handle)


def expire():
    root = _root()
    if not root.is_dir():
        return
    cutoff = time.time() - EXPIRES_AFTER
    for folder in root.iterdir():
        if not re.fullmatch("[0-9a-f]{64}", folder.name) or not folder.is_dir():
            continue
        try:
            if folder.stat().st_mtime < cutoff:
                with _locked(folder) as acquired:
                    if acquired and folder.stat().st_mtime < cutoff:
                        shutil.rmtree(folder)
        except FileNotFoundError:
            continue


def _position(state):
    offset = state["offset"]
    return {"next_file": len(state["files"]) - int(offset > 0), "offset": offset}


def _receive(folder, state, post, parts):
    position = _position(state)
    if post.get("position") != f"{position['next_file']}:{position['offset']}":
        # Lost acknowledgement or a concurrent retry. Report the durable cursor.
        return position
    sizes = json.loads(post.get("part_sizes", "[]"))
    if not parts or not isinstance(sizes, list) or len(sizes) != len(parts):
        raise ValueError(INCOMPLETE)
    folder.mkdir(mode=0o700, exist_ok=True)
    for part, total in zip(parts, sizes):
        offset = state["offset"]
        index = len(state["files"]) - int(offset > 0)
        if (type(total) is not int or total < offset + part.size or (total and not part.size)
                or (offset and state["files"][index] != [part.name, total])):
            raise ValueError(INCOMPLETE)
        path = folder / str(index)
        # A request interrupted before the cursor update can safely rewrite its own bytes.
        with path.open("r+b" if offset else "wb") as output:
            if offset and output.seek(0, 2) < offset:
                raise ValueError(INCOMPLETE)
            output.seek(offset)
            for chunk in part.chunks():
                output.write(chunk)
            output.truncate()
            if output.tell() != offset + part.size:
                raise ValueError(INCOMPLETE)
        if not offset:
            state["files"].append([part.name, total])
        state["offset"] = offset + part.size if offset + part.size < total else 0
    tmp = folder / "progress.tmp"
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(folder / "progress.json")
    return _position(state)


def transfer(kb, user, post, parts, page_embed):
    step = post.get("record_transfer")
    if step not in ("status", "stage", "commit") or post.get("record_mode") not in ("group", "append"):
        raise ValueError("请选择登记方式。")
    mode, title, row, doc, key = tracker_items.upload_target(kb, user, post)
    token = hashlib.sha256(f"{kb.pk}:{user.pk}:{key.hex}".encode()).hexdigest()
    folder = _root() / token
    try:
        with _locked(folder) as acquired:
            if not acquired:
                raise ValueError(BUSY_MESSAGE)
            saved = tracker_items.existing_upload(kb, user, key, row, doc)
            if saved is not None:
                return {"item_id": saved}
            path = folder / "progress.json"
            target = [mode, title, row, str(doc)]
            state = (json.loads(path.read_text(encoding="utf-8")) if path.exists()
                     else {"files": [], "offset": 0, "target": target})
            if target != state["target"]:
                raise ValueError("上传标识已使用，请重新选择文件。")
            if step == "status":
                return _position(state)
            if step == "stage":
                return _receive(folder, state, post, parts)
            if (state["offset"] or not state["files"]
                    or post.get("file_count") != str(len(state["files"]))):
                raise ValueError(INCOMPLETE)
            files = []
            for index, (name, size) in enumerate(state["files"]):
                file = StagedUpload(name, staged_path=folder / str(index))
                if file.size != size:
                    raise ValueError(INCOMPLETE)
                files.append(file)
            # Recheck the destination, fields, ZIP expansion rules and permissions under
            # the ordinary upload transaction. No partial group or intermediate OCR jobs.
            item, = tracker_items.upload(kb, user, files, post, page_embed)
            shutil.rmtree(folder, ignore_errors=True)
            return {"item_id": item}
    except OSError as exc:
        logger.exception("暂存上传文件失败 kb=%s", kb.pk)
        raise ValueError("服务器暂时无法保存上传文件，请检查可用磁盘空间后重试。") from exc
