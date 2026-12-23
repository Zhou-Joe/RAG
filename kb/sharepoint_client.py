"""Read a fixed Microsoft 365 folder through tenant-owned Power Automate flows."""
import base64
import binascii
import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import parse_qs, urlsplit

from cryptography.fernet import InvalidToken

from .document_formats import PPT_MAX_BYTES, PPT_SIZE_ERROR, PRESENTATION_TYPES
from .feed_credentials import _cipher
from .feed_http import ResponseInterrupted, ResponseLimitExceeded, TransferDeadlineExceeded, read_url
from .tracker_archives import MANUAL_FILE_TYPES

MAX_FILE = 50 * 1024 * 1024
MAX_ITEMS = 20_000
INTERVALS = (15, 30, 60, 360, 1440)
# A Windows shared folder read over SMB, with its own account. It shares the folder source lifecycle.
SHARE = "share"
SHARE_AUTH = "password"
FLOW_HOSTS = (".environment.api.powerplatform.com", ".logic.azure.com",
              ".environment.api.powerplatform.cn", ".logic.azure.cn")


class FolderError(ValueError):
    """A user-facing message which can safely be persisted in run history."""


class ResponseTooLarge(FolderError):
    """A smaller time range may fit in the workflow response."""


class SlowDownload(FolderError):
    """A workflow download may succeed with a smaller query window."""


class InterruptedDownload(SlowDownload):
    """The workflow timed out or disconnected before sending the complete response."""


class WorkflowUnavailable(FolderError):
    """Further files in this scan would hit the same access or service failure."""


def flow_url(value):
    try:
        parts = urlsplit(value)
        valid = (len(value) <= 8000 and parts.scheme == "https"
                 and (parts.hostname or "").endswith(FLOW_HOSTS) and parts.port in (None, 443)
                 and not parts.username and not parts.password and not parts.fragment
                 and re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)*/workflows/[A-Za-z0-9-]+/triggers/[A-Za-z0-9_-]+/paths/invoke", parts.path)
                 and not any(c.isspace() or ord(c) < 32 or c == "\\" for c in value))
    except ValueError:
        valid = False
    if not valid:
        raise FolderError("请粘贴 Power Automate 中 HTTP 触发器的 HTTPS 调用地址。")
    return value


def unpack(source):
    if not source or not source.connection:
        return {}
    try:
        return json.loads(_cipher().decrypt(source.connection.encode()))
    except (ValueError, InvalidToken) as exc:
        raise FolderError("无法解密连接配置，请恢复服务器的凭据密钥。") from exc


def pack(config):
    return _cipher(create=True).encrypt(json.dumps(config).encode()).decode()


def folder_path(value):
    value = value.strip().strip("/")
    if (len(value) > 500 or any(ord(c) < 32 for c in value) or "\\" in value
            or "://" in value or any(p in (".", "..") for p in value.split("/"))):
        raise FolderError("请填写文件清单中的文件夹路径。")
    return "/".join(p for p in value.split("/") if p)


MAX_SELECTION = 500


def only_files(value, previous=()):
    """Chosen file names or full paths, one per line; nothing chosen means every listed file."""
    if value is None:  # A post without the field keeps what was saved.
        return list(previous)
    chosen, seen = [], set()
    for line in value.splitlines():
        name = line.strip().replace("\\", "/").strip("/")
        if not name:
            continue
        if len(name) > 500 or any(ord(c) < 32 for c in name):
            raise FolderError("指定的文件名过长或含有无效字符。")
        if name.casefold() not in seen:
            seen.add(name.casefold())
            chosen.append(name)
    if len(chosen) > MAX_SELECTION:
        raise FolderError(f"一次最多指定 {MAX_SELECTION} 个文件，请改用路径筛选。")
    return chosen


def selection(config):
    """The saved selection as case-folded lookup keys; empty when every listed file is wanted."""
    return {name.replace("\\", "/").strip("/").casefold() for name in config.get("only") or []}


def selected(file, only):
    return not only or file.name.casefold() in only or file.path.casefold() in only


MAX_RUN_FILES = 500


def run_cap(value, previous=None):
    """How many files one run may download; nothing means every file that changed."""
    if value is None:  # A post without the field keeps what was saved.
        return previous
    text = value.strip()
    if not text:
        return None
    if not re.fullmatch(r"[0-9]{1,3}", text) or not 1 <= int(text) <= MAX_RUN_FILES:
        raise FolderError(f"每轮最多同步的文件数请填 1 到 {MAX_RUN_FILES} 的整数，或留空。")
    return int(text)


def folder_head(file):
    """The first two folder levels of a listed file: what a person needs to choose a path filter."""
    path, name = file.path, file.name.casefold()
    trail = path[:len(path) - len(file.name)] if path.casefold().endswith(name) else path
    return "/".join(trail.strip("/").split("/")[:2]) or "(根目录)"


def application_ids(tenant, client):
    try:
        return {key: str(uuid.UUID(value.strip())) if value.strip() else ""
                for key, value in (("tenant_id", tenant), ("client_id", client))}
    except (AttributeError, ValueError):
        raise FolderError("租户 ID 和应用 ID 必须为有效的 UUID。") from None


def credential_value(value):
    value = value.strip()
    if len(value) > 16384 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise FolderError("凭据格式无效。")
    return value


def share_path(value):
    """A full UNC path. A mapped drive letter belongs to one person's Windows profile, not to the server."""
    value = (value or "").strip().replace("/", "\\").rstrip("\\")
    parts = value.split("\\")
    valid = (value.startswith("\\\\") and 4 <= len(value) <= 2000 and len(parts) > 3
             and 0 < len(parts[2]) <= 253 and not any(c.isspace() for c in parts[2])
             and 0 < len(parts[3]) <= 80 and all(
                 0 < len(part) <= 255 and part not in (".", "..") and not any(c in '<>:"|?*' or ord(c) < 32 for c in part)
                 for part in parts[2:]))
    if not valid:
        raise FolderError("请填写完整的共享文件夹路径（\\\\服务器\\共享名\\文件夹），不要使用映射的盘符。")
    return value


def share_user(value):
    value = (value or "").strip()
    if not 0 < len(value) <= 256 or any(ord(c) < 32 for c in value):
        raise FolderError("请填写有权限读取该共享文件夹的账号。")
    return value


def share_config(post, old, minutes):
    """A shared folder keeps its own path and account. The stored password follows both, never a new one."""
    path, user = share_path(post.get("sp_share_path", "")), share_user(post.get("sp_share_user", ""))
    supplied = credential_value(post.get("sp_share_password", ""))
    same = (old.get("path", "").casefold() == path.casefold()
            and old.get("username", "").casefold() == user.casefold())
    if old.get("secret") and not supplied and not same:
        raise FolderError("更改共享文件夹路径或账号后，请重新填写密码。")
    config = {"path": path, "username": user, "secret": supplied or (old.get("secret", "") if same else "")}
    if chosen := only_files(post.get("sp_only"), old.get("only", [])):
        config["only"] = chosen
    if cap := run_cap(post.get("sp_cap"), old.get("cap")):
        config["cap"] = cap
    fields = dict(provider=SHARE, auth_mode=SHARE_AUTH, folder=folder_path(post.get("sp_folder", "")),
                  interval_minutes=minutes, mirror_deletes=post.get("sp_mirror") == "on")
    return fields, config


def form_config(post, source=None, *, personal_entra=False):
    old = unpack(source)
    creating_mail = post.get("purpose") == "outlook"
    provider = post.get("sp_provider", source.provider if source else "outlook" if creating_mail else "sharepoint")
    if (source and (source.provider == "outlook") != (provider == "outlook")) or (creating_mail and provider != "outlook"):
        raise FolderError("不能在文件夹和邮箱之间切换来源，请新建知识库。")
    if source and (source.provider == SHARE) != (provider == SHARE):
        raise FolderError("不能在共享文件夹和云文件夹之间切换来源，请新建知识库。")
    try:
        minutes = int(post.get("sp_interval", "60"))
    except (TypeError, ValueError):
        minutes = 0
    if provider == SHARE:
        if minutes not in INTERVALS:
            raise FolderError("请选择有效的同步频率。")
        return share_config(post, old, minutes)
    mode = post.get("sp_auth", source.auth_mode if source else "application")
    layout = post.get("sp_layout", old.get("layout", "single"))
    if (provider not in ("sharepoint", "onedrive", "outlook") or mode not in ("application", "bearer", "signed")
            or layout not in ("single", "separate")):
        raise FolderError("请选择有效的工作流和认证方式。")
    if provider == "outlook":
        from .outlook_client import outlook_config
        return outlook_config(post, old, mode, layout, minutes, personal_entra)
    if minutes not in INTERVALS:
        raise FolderError("请选择有效的同步频率。")
    config = {"layout": layout}
    for key in ("list_url", "content_url"):
        value = (post.get("sp_" + key) or "").strip() or old.get(key, "")
        if key == "content_url" and layout == "single":
            value = ""
        config[key] = flow_url(value) if value else ""
    # A library that never chose files or a limit keeps its stored configuration exactly as before.
    if chosen := only_files(post.get("sp_only"), old.get("only", [])):
        config["only"] = chosen
    if cap := run_cap(post.get("sp_cap"), old.get("cap")):
        config["cap"] = cap
    if mode == "application" and not personal_entra:
        previous = old if source and source.auth_mode == mode else {}
        config.update(application_ids(post.get("sp_tenant_id", previous.get("tenant_id", "")),
                                      post.get("sp_client_id", previous.get("client_id", ""))))
    if mode == "bearer" or (mode == "application" and not personal_entra):
        supplied = credential_value(post.get("sp_secret" if mode == "application" else "sp_token", ""))
        if mode == "bearer" and supplied:
            supplied = re.sub(r"^Bearer\s+", "", supplied, flags=re.I)
            if not supplied.isascii() or any(c.isspace() for c in supplied):
                raise FolderError("请粘贴完整的访问令牌。")
        # A hidden stored secret must never be forwarded to a newly supplied flow.
        bound = source and source.auth_mode == mode and all(
            config.get(k, "") == old.get(k, "") for k in ("tenant_id", "client_id", "list_url", "content_url"))
        if old.get("secret") and not supplied and not bound and source and source.auth_mode == mode:
            raise FolderError("更改工作流或身份后，请重新填写凭据。")
        config["secret"] = supplied or (old.get("secret", "") if bound else "")
    fields = dict(provider=provider, auth_mode=mode, folder=folder_path(post.get("sp_folder", "")),
                  interval_minutes=minutes, mirror_deletes=post.get("sp_mirror") == "on")
    return fields, config


def check_config(config, mode, *, listing_only=False):
    if mode == SHARE_AUTH:
        if not all(config.get(key) for key in ("path", "username", "secret")):
            raise FolderError("请填写共享文件夹路径、账号和密码。")
        return
    urls = [config.get("list_url")]
    if config.get("layout") == "separate" and not listing_only:
        urls.append(config.get("content_url"))
    if not all(urls):
        raise FolderError("请填写目录及文件内容所用的工作流地址。")
    urls = [flow_url(url) for url in urls]
    if len({(urlsplit(url).hostname or "").endswith(".cn") for url in urls}) != 1:
        raise FolderError("目录和内容工作流必须位于同一个 Microsoft 云。")
    if mode == "signed":
        if not all(parse_qs(urlsplit(url).query).get("sig") for url in urls):
            raise FolderError("所选认证方式需要带签名的工作流地址。")
    elif not config.get("secret"):
        raise FolderError("请填写当前认证方式的凭据。")
    elif mode == "application" and not (config.get("tenant_id") and config.get("client_id")):
        raise FolderError("请填写租户 ID 和应用 ID。")


def _json(raw, message):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        raise FolderError(message) from None


def _request(url, **options):
    try:
        return read_url(url, method="POST", **options)
    except FolderError:
        raise  # The sync lease was lost during the download.
    except ValueError as exc:
        # Only the workflow JSON request benefits from splitting the search window.
        if options.get("form_body") is not None:
            raise WorkflowUnavailable("无法获取 Microsoft Entra 令牌，请检查服务器到登录服务的网络连接。") from None
        if isinstance(exc, ResponseLimitExceeded):
            raise ResponseTooLarge("工作流响应过大，请缩小同步范围。") from exc
        if isinstance(exc, TransferDeadlineExceeded):
            raise SlowDownload("工作流数据下载超时，请缩小同步范围或稍后重试。") from exc
        if isinstance(exc, ResponseInterrupted):
            reason = {
                "ReadTimeout": "等待工作流返回数据超时",
                "ReadError": "读取工作流数据时连接中断",
                "RemoteProtocolError": "工作流返回的 HTTP 响应不完整或格式无效",
            }.get(exc.kind, "工作流响应中断")
            raise InterruptedDownload(reason + "，请检查工作流运行历史。") from None
        raise FolderError("无法连接或读取工作流响应，请检查服务器网络和工作流运行历史。") from None


@dataclass(frozen=True)
class RemoteFile:
    key: str
    identifier: str
    name: str
    path: str
    version: str
    size: int | None
    item_id: int | None

    @property
    def supported(self):
        return not self.name.startswith("~$") and PurePosixPath(self.name).suffix[1:].lower() in MANUAL_FILE_TYPES

    @property
    def is_presentation(self):
        return PurePosixPath(self.name).suffix[1:].lower() in PRESENTATION_TYPES

    @property
    def max_bytes(self):
        return PPT_MAX_BYTES if self.is_presentation else MAX_FILE

    def check_size(self, size):
        if size is not None and size > self.max_bytes:
            raise FolderError(PPT_SIZE_ERROR if self.is_presentation else "文件超过 50 MiB 同步上限。")


def _hash(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def _usable(file, mime, raw):
    """The body is the file itself: right type and size, with the right signature for Office and PDF files."""
    ext = PurePosixPath(file.name).suffix.lower()
    signatures = {".docx": b"PK", ".xlsx": b"PK", ".xlsm": b"PK", ".png": b"\x89PNG\r\n\x1a\n",
                  ".pptx": b"PK\x03\x04", ".ppt": b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
                  ".jpg": b"\xff\xd8", ".jpeg": b"\xff\xd8"}
    return bool(raw) and len(raw) <= file.max_bytes and "text/html" not in mime and (
        ext not in signatures or raw.startswith(signatures[ext])) and (
        ext != ".pdf" or b"%PDF-" in raw[:1024]) and (file.size is None or len(raw) == file.size)


def _base64_text(raw):
    """A Response action that returns the file's base64() sends bare base64 as text/plain."""
    try:
        text = "".join(raw.decode("ascii").split())
    except UnicodeDecodeError:
        return None
    if len(text) % 4 or not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", text):
        return None
    try:
        return base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error):
        return None


def remote_file(row, provider, source_scope=""):
    if not isinstance(row, dict):
        raise FolderError("目录工作流返回了无效的文件记录。")
    if str(row.get("{IsFolder}", row.get("IsFolder", False))).lower() == "true":
        return None
    ident = row.get("{Identifier}") or row.get("Id") or row.get("id")
    name = row.get("{FilenameWithExtension}") or row.get("Name") or row.get("name")
    if (not isinstance(ident, str) or not 0 < len(ident) <= 6000 or not isinstance(name, str)
            or not 0 < len(name) <= 255 or name in (".", "..") or "/" in name or "\\" in name
            or any(ord(c) < 32 for c in name)):
        raise FolderError("目录记录缺少有效的文件标识或文件名。")
    # List item numbers are local to a SharePoint library. Prefer a drive or
    # global identity; otherwise scope to the flow, ignoring signature rotation.
    namespace = row.get("{DriveId}") or source_scope
    stable = (row.get("UniqueId") or row.get("{DriveItemId}") or row.get("ID") or ident) if provider == "sharepoint" else ident
    path = row.get("{FullPath}") or row.get("Path") or ""
    if not isinstance(path, str):
        raise FolderError("目录记录的文件路径无效。")
    stamp = row.get("ETag") or row.get("@odata.etag") or row.get("{VersionNumber}") or row.get("Modified") or row.get("LastModified")
    raw_size = row.get("Size")
    size = int(raw_size) if str(raw_size).isascii() and str(raw_size).isdigit() and len(str(raw_size)) < 18 else None
    item_id = str(row.get("ID") or row.get("ItemId") or "")
    numeric_id = int(item_id) if provider == "sharepoint" and re.fullmatch(r"[1-9][0-9]{0,9}", item_id) else None
    return RemoteFile(_hash(provider, namespace, str(stable)), ident, name, path.strip("/"),
                      _hash(name, stamp, size) if stamp is not None else "", size, numeric_id)


class FolderClient:
    def __init__(self, config, mode, *, local_ipv4=None):
        check_config(config, mode, listing_only=True)
        self.config = config
        self.mode = mode
        self.local_ipv4 = local_ipv4
        self.token = ""
        self.expires = 0

    def _headers(self):
        if self.mode == "signed":
            return {}
        if self.mode == "bearer":
            return {"Authorization": "Bearer " + self.config["secret"]}
        if time.monotonic() >= self.expires:
            china = urlsplit(self.config["list_url"]).hostname.endswith(".cn")
            authority = "login.chinacloudapi.cn" if china else "login.microsoftonline.com"
            audience = "https://service.powerautomate.cn/" if china else "https://service.flow.microsoft.com/"
            tenant = uuid.UUID(self.config["tenant_id"])
            status, _, raw = _request(f"https://{authority}/{tenant}/oauth2/v2.0/token", form_body={
                "grant_type": "client_credentials", "client_id": self.config["client_id"],
                "client_secret": self.config["secret"], "scope": audience + "/.default"}, limit=65536,
                local_ipv4=self.local_ipv4)
            if status != 200:
                raise WorkflowUnavailable(f"Microsoft Entra 拒绝签发令牌（HTTP {status}）。请检查应用凭据和租户访问策略。")
            data = _json(raw, "Microsoft Entra 返回了无效的令牌。")
            if not isinstance(data, dict) or not isinstance(data.get("access_token"), str) or not data["access_token"]:
                raise FolderError("Microsoft Entra 返回了无效的令牌。")
            self.token = data["access_token"]
            try:
                ttl = int(data.get("expires_in", 300))
            except (ValueError, TypeError):
                ttl = 300
            self.expires = time.monotonic() + max(0, ttl - 60)
        return {"Authorization": "Bearer " + self.token}

    def _call(self, url, body, limit, **transfer):
        status, headers, raw = _request(url, headers=self._headers(), json_body=body, limit=limit,
                                        timeout_seconds=110, local_ipv4=self.local_ipv4, **transfer)
        if status != 200:
            if status in (401, 403):
                raise WorkflowUnavailable(f"工作流拒绝访问（HTTP {status}）。请检查令牌、触发器允许的身份及租户策略。")
            if status == 413:
                raise ResponseTooLarge("工作流返回 HTTP 413。请缩小同步范围。")
            if status == 409:
                raise WorkflowUnavailable("目录工作流报告清单不完整，请检查分页或缩小范围。")
            if status == 504 and self.config.get("outlook"):
                raise InterruptedDownload("Outlook 工作流网关超时（HTTP 504），请检查工作流运行历史。")
            if status in (429, 503, 504):
                raise WorkflowUnavailable(f"工作流暂时不可用（HTTP {status}），请稍后重试。")
            raise FolderError(f"工作流返回 HTTP {status}。请检查「响应」动作和运行历史。")
        return headers.get("content-type", "").lower(), raw

    def listing(self, provider, folder, checkpoint=lambda: None):
        endpoint = urlsplit(self.config["list_url"])
        scope = (endpoint.hostname or "") + endpoint.path
        result, cursors, cursor, total = {}, set(), "", 0
        while True:
            checkpoint()
            _, raw = self._call(self.config["list_url"], {"cursor": cursor} if cursor else {}, 16 * 1024 * 1024)
            page = _json(raw, "目录工作流需要返回 JSON 文件清单。")
            rows = page.get("value") if isinstance(page, dict) else page
            if not isinstance(rows, list):
                raise FolderError("目录工作流需要返回包含 value 数组的文件清单。")
            total += len(rows)
            if total > MAX_ITEMS:
                raise FolderError("本次清单超过两万项，请缩小工作流的文件夹范围。")
            for row in rows:
                file = remote_file(row, provider, scope)
                if file is None:
                    continue
                if folder:
                    if not file.path:
                        raise FolderError("使用路径筛选时，目录工作流必须返回每个文件的完整路径。")
                    if not file.path.casefold().startswith(folder.casefold() + "/"):
                        continue
                if file.key in result and file != result[file.key]:
                    raise FolderError("清单中同一文件存在冲突版本，请重试。")
                result[file.key] = file
            cursor = page.get("nextCursor") if isinstance(page, dict) else ""
            if not cursor:
                if isinstance(page, dict) and any(page.get(key) for key in ("nextLink", "@odata.nextLink", "odata.nextLink", "hasMore")):
                    raise FolderError("目录清单尚有下一页，请在目录动作启用分页或返回 nextCursor。")
                return result
            if not isinstance(cursor, str) or len(cursor) > 8000 or cursor in cursors or len(cursors) >= 500:
                raise FolderError("目录工作流返回了无效或重复的分页标记。")
            cursors.add(cursor)

    def notice(self):
        """A listing here is complete or raises; a shared folder reports what it could not read."""
        return ""

    def content(self, file):
        check_config(self.config, self.mode)
        file.check_size(file.size)
        url = self.config["content_url"] if self.config["layout"] == "separate" else self.config["list_url"]
        body = {"operation": "content", "id": file.identifier}
        if file.item_id is not None:
            body["itemId"] = file.item_id
        mime, raw = self._call(url, body, (file.max_bytes * 4 // 3) + 65536)
        # An existing list-only flow may return its manifest even for a content request.
        looks_json = raw[:128].lstrip().startswith((b"{", b"["))
        if "json" in mime or looks_json:
            try:
                envelope = json.loads(raw)
            except (ValueError, UnicodeError):
                envelope = None
            if isinstance(envelope, dict) and isinstance(envelope.get("$content"), str):
                try:
                    raw = base64.b64decode(envelope["$content"], validate=True)
                except (ValueError, binascii.Error):
                    raise FolderError("内容工作流返回的 Base64 无效。") from None
            elif ("json" in mime or isinstance(envelope, dict) and "value" in envelope
                  or isinstance(envelope, list) and any(isinstance(row, dict) and
                        ("{Identifier}" in row or "Id" in row) for row in envelope)):
                raise FolderError("已读到目录，内容工作流仍需返回「获取文件内容」的正文。")
        if not _usable(file, mime, raw):
            # The body itself always wins; a base64 decode is only taken when it holds the right file.
            decoded = _base64_text(raw)
            if decoded is None or not _usable(file, mime, decoded):
                file.check_size(len(decoded if decoded is not None else raw))
                raise FolderError("文件为空、大小不符或响应类型有误，请检查内容工作流。")
            raw = decoded
        return raw
