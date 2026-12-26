"""Library-local directories. Filing leaves each document's storage, index and tracker intact."""
import hashlib
import json
import unicodedata
from collections import defaultdict
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.views.decorators.http import require_POST

from . import access
from .db_retry import retry_on_db_lock
from .models import Document, DocumentFolder, DocumentPlacement, FeedRecord, KnowledgeBase, SharePointFile

CHANGED = "目录或文件已变化，请刷新后重新选择。"
DUPLICATE = "目标文件夹内已有同名文件夹，请换一个名称。"


def _name(raw):
    name = unicodedata.normalize("NFC", raw.strip()) if isinstance(raw, str) else ""
    if (not name or len(name) > 160 or name in {".", ".."} or "/" in name or "\\" in name
            or not name.isprintable()):
        raise ValueError("请输入 1 至 160 个字符的文件夹名称，不能包含路径分隔符或控制字符。")
    return name


def _folder_id(value):
    if not isinstance(value, str):
        raise ValueError(CHANGED)
    try:
        return UUID(value) if value else None
    except ValueError:
        raise ValueError(CHANGED) from None


def upload_folder(kb, folder_id):
    """Resolve inside the same transaction as the upload."""
    if not folder_id:
        return None
    folder = kb.document_folders.select_for_update().filter(pk=_folder_id(folder_id)).first()
    if not folder:
        raise ValueError("上传目标文件夹已不存在，请重新选择。")
    return folder


def _entries(kb, user):
    from .document_list import document_entries
    from .views import _scope_docs
    return document_entries(kb, _scope_docs(kb, user, include_disabled=True),
                            metadata_only=True, grouping_only=True)


def _placements(kb, entries):
    # A grouped upload may render as one file, and a sync revision gets a new UUID.
    items, documents, feeds = {}, {}, {}
    for folder, item, doc, current, pending, child in DocumentPlacement.objects.filter(
            folder__kb=kb).values_list("folder_id", "item_id", "document_id", "sync_file__current_id",
                                       "sync_file__pending_id", "feed_record__kb_id"):
        if item:
            items[item] = folder
        elif child:
            feeds[child] = folder
        else:
            for pk in (doc, current, pending):
                if pk:
                    documents[pk] = folder
    result = {}
    for key, entry in entries.items():
        doc = entry.sources[0]
        folder = items.get(doc.tracker_item_id) or documents.get(doc.pk) or feeds.get(doc.kb_id)
        if folder:
            result[key] = str(folder)
    return result


def _folder_list(kb):
    return [{"id": str(pk), "parent": str(parent or ""), "name": name}
            for pk, parent, name in kb.document_folders.order_by("name_key", "pk").values_list(
                "pk", "parent_id", "name")]


def filing(kb, entries):
    folders = _folder_list(kb)
    return {"folders": folders, "placements": _placements(kb, entries) if folders else {}}


def _selection(data, field):
    values = data.get(field, [])
    if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
        raise ValueError("请选择有效的文件或文件夹。")
    return set(values)


def _descendants(folders, selected):
    children = defaultdict(list)
    for folder in folders.values():
        children[folder.parent_id].append(folder.pk)
    result = set()
    todo = list(selected)
    while todo:
        pk = todo.pop()
        if pk not in result:
            result.add(pk)
            todo.extend(children[pk])
    return result


def _top_level(folders, selected):
    """Selected descendants travel with their parent and retain the relative path."""
    for pk in selected:
        parent = folders[pk].parent_id
        while parent and parent not in selected:
            parent = folders[parent].parent_id
        if parent is None:
            yield pk


def _move_entries(kb, documents, destination):
    if not documents:
        return
    targets = defaultdict(set)
    sync = {}
    for pk, current, pending in SharePointFile.objects.filter(source__kb=kb).filter(
            Q(current_id__in=documents) | Q(pending_id__in=documents)).values_list("pk", "current_id", "pending_id"):
        sync.update({key: pk for key in (current, pending) if key})
    feeds = dict(FeedRecord.objects.filter(feed__kb=kb, kb_id__in={d.kb_id for d in documents.values()})
                 .values_list("kb_id", "pk"))
    for doc in documents.values():
        if doc.tracker_item_id:
            targets["item_id"].add(doc.tracker_item_id)
        elif doc.pk in sync:
            targets["sync_file_id"].add(sync[doc.pk])
        elif doc.kb_id in feeds:
            targets["feed_record_id"].add(feeds[doc.kb_id])
        else:
            targets["document_id"].add(doc.pk)
    if "item_id" in targets and Document.objects.filter(
            tracker_item_id__in=targets["item_id"]).exclude(pk__in=documents).exists():
        raise ValueError("请将同一记录的来源文件一起移动。")
    for field, ids in targets.items():
        placed = DocumentPlacement.objects.filter(folder__kb=kb, **{field + "__in": ids})
        if destination is None:
            placed.delete()
        else:
            existing = set(placed.values_list(field, flat=True))
            placed.update(folder=destination)
            DocumentPlacement.objects.bulk_create([
                DocumentPlacement(folder=destination, **{field: pk}) for pk in ids - existing
            ])


def _delete_snapshot(kb, user, folders, subtree, documents, positions):
    ids = set(documents)
    children = {d.kb_id for d in documents.values()}
    places = DocumentPlacement.objects.filter(folder__kb=kb, folder_id__in=subtree)
    if (places.filter(feed_record__deleted=False).exists() or
            FeedRecord.objects.filter(Q(kb_id__in=children) | Q(document_id__in=ids) |
                                      Q(pending_document_id__in=ids)).exists() or
            KnowledgeBase.objects.filter(pk__in=children, slug__startswith="syncitem-").exists()):
        raise ValueError("所选内容包含由数据源管理的自动更新文档。请先将这些文档移出待删除的文件夹。")
    # Do not cascade through a folder containing material outside the visible selection.
    occupants = Document.objects.filter(
        Q(pk__in=places.values("document_id")) | Q(tracker_item_id__in=places.values("item_id")) |
        Q(pk__in=places.values("sync_file__current_id")) | Q(pk__in=places.values("sync_file__pending_id")))
    if occupants.exclude(pk__in=ids).exists():
        raise ValueError("文件夹内还有当前列表不可见的文件，无法删除。")
    from .document_bulk_delete import _sync_selection
    remote = _sync_selection(kb, ids, ()) if ids else {}
    data = [str(kb.pk), str(user.pk),
            sorted((str(pk), str(folders[pk].parent_id), folders[pk].name) for pk in subtree),
            sorted((str(pk), str(doc.tracker_item_id), positions[pk], remote.get(pk)) for pk, doc in documents.items())]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest(), len(set(remote.values()))


def _apply(kb, user, data):
    action = data.get("action")
    folders = {f.pk: f for f in kb.document_folders.select_for_update()}
    if action in ("create", "move"):
        dest = _folder_id(data.get("destination", ""))
        if dest and dest not in folders:
            raise ValueError(CHANGED)
        destination = folders.get(dest)
    if action in ("create", "rename"):
        if action == "create":
            folder = DocumentFolder(kb=kb, parent=destination)
        else:
            folder = folders.get(_folder_id(data.get("folder")))
            if not folder:
                raise ValueError(CHANGED)
        folder.name = _name(data.get("name"))
        folder.save()
        # Creating or renaming a directory does not need to read any documents.
        return {"message": "已新建文件夹。" if action == "create" else "已重命名文件夹。",
                "folder": str(folder.pk), "folders": _folder_list(kb)}
    if action not in ("move", "preview_delete", "delete"):
        raise ValueError("未知的文件夹操作。")
    selected = {_folder_id(key) for key in _selection(data, "folders")}
    keys = _selection(data, "entries")
    singles = _selection(data, "documents")
    entries = _entries(kb, user)
    if not selected <= folders.keys() or not keys <= entries.keys():
        raise ValueError(CHANGED)
    if not (keys or selected or singles):
        raise ValueError("请先选择文件或文件夹。")
    subtree = _descendants(folders, selected)
    paths = _placements(kb, entries)
    descendants = {str(pk) for pk in subtree}
    inside = {key for key, parent in paths.items() if parent in descendants}
    if action == "move":
        if singles:
            raise ValueError("请移动整组记录。")
        if dest in subtree:
            raise ValueError("不能将文件夹移入自身或下级文件夹。")
        keys -= inside
    else:
        keys |= inside
    documents, positions = {}, {}
    for key, entry in entries.items():
        for doc in entry.sources:
            if key in keys or str(doc.pk) in singles:
                documents[doc.pk] = doc
                positions[doc.pk] = paths.get(key, "")
    if singles - {str(pk) for pk in documents}:
        raise ValueError(CHANGED)
    if Document.objects.filter(access.managed_q(user, "kb__"), pk__in=documents).count() != len(documents):
        raise PermissionDenied
    if action == "move":
        move_folders = list(_top_level(folders, selected))
        kb.document_folders.filter(pk__in=move_folders).update(parent=destination)
        _move_entries(kb, documents, destination)
        return {"message": "已移动所选内容。", "filing": filing(kb, entries)}
    digest, synced = _delete_snapshot(kb, user, folders, subtree, documents, positions)
    signer = signing.TimestampSigner(salt="kb.document-folders.delete")
    if action == "preview_delete":
        return {"token": signer.sign(digest), "document_count": len(documents),
                "folder_count": len(subtree), "synced_count": synced}
    token = data.get("token")
    try:
        if not isinstance(token, str) or signer.unsign(token, max_age=600) != digest:
            raise signing.BadSignature()
    except signing.BadSignature:
        raise ValueError("删除范围已变化或确认已过期，请重新确认。") from None
    from .document_bulk_delete import delete_documents
    count = delete_documents(user, kb, documents)
    if subtree:
        kb.document_folders.filter(pk__in=subtree).delete()
    return {"message": f"已删除 {len(subtree)} 个文件夹、{count} 个文件。",
            "filing": filing(kb, _entries(kb, user))}


@retry_on_db_lock(message="文件夹正由其他操作更新，请稍后重试。")
@transaction.atomic
def _write(slug, user, data):
    kb = KnowledgeBase.objects.select_for_update().filter(slug=slug, parent=None).first()
    if not kb or not access.kb_accessible(user, kb):
        raise Http404
    if not access.can_manage_kb(user, kb):
        raise PermissionDenied
    return _apply(kb, user, data)


@login_required
@require_POST
def manage(request, slug):
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError("操作参数无效。")
        result = _write(slug, request.user, data)
    except (json.JSONDecodeError, UnicodeError, RecursionError):
        return JsonResponse({"ok": False, "message": "操作参数无效。"}, status=400)
    except (Http404, PermissionDenied):
        return JsonResponse({"ok": False, "message": "没有权限管理这些文件。"}, status=403)
    except IntegrityError:
        return JsonResponse({"ok": False, "message": DUPLICATE}, status=409)
    except ValueError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=409)
    return JsonResponse({"ok": True, **result})
