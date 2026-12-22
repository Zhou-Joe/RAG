"""Read one Windows shared folder over SMB, signed in with the account its owner stored."""
import logging
import os
from datetime import datetime, timezone

from .sharepoint_client import MAX_ITEMS, SHARE, SHARE_AUTH, FolderError, RemoteFile, _hash, _usable, check_config

logger = logging.getLogger(__name__)

# smbclient is imported on first use, so tests and hosts without the package still load everything else.
smb = None
DIRECTORY, REPARSE_POINT = 0x10, 0x400
# A symbolic link or a junction is left alone: following either could leave the chosen folder.
LINKS = (0xA0000003, 0xA000000C)
# Windows error codes a person can act on.
SIGN_IN_FAILED = (0xC000006D, 0xC0000064, 0xC000006A, 0xC000006E, 0xC0000072, 0xC0000071, 0xC000022A,
                  0xC0000234, 0xC000015B)
DENIED = (0xC0000022, 0xC0000061)
NOT_FOUND = (0xC0000034, 0xC000003A, 0xC00000BE, 0xC00000CC)
IN_USE = (0xC0000043, 0xC0000217)


def _library():
    global smb
    if smb is None:
        try:
            import smbclient
        except ImportError as exc:
            raise FolderError("服务器缺少读取共享文件夹的组件，请更新部署后重试。") from exc
        smb = smbclient
    return smb


def _mtime_ns(value):
    """A listing carries the datetime smbclient made of the Windows time, or that raw count."""
    if isinstance(value, int):
        return (value - 116444736000000000) * 100
    if isinstance(value, datetime):
        value = value.replace(tzinfo=value.tzinfo or timezone.utc)
        delta = value - datetime(1970, 1, 1, tzinfo=timezone.utc)
        return (delta.days * 86400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1000
    return 0


def _failure(exc, *, reading=False):
    """What a person can act on, without the account's details; safe to keep in run history."""
    from smbprotocol.exceptions import SMBAuthenticationError, SMBConnectionClosed, SMBOSError
    logger.warning("Shared folder request failed", exc_info=True)
    status = getattr(exc, "ntstatus", None) or getattr(exc, "status", None)
    if status in SIGN_IN_FAILED or isinstance(exc, SMBAuthenticationError):
        return FolderError("共享盘拒绝了账号或密码，请检查密码、账号是否带域名，以及该账号是否允许从网络登录。")
    if status in DENIED:
        return FolderError("账号没有权限读取这个共享文件夹，请检查共享权限和文件夹权限。")
    if status in NOT_FOUND:
        if reading:
            return FolderError("文件在读取前已被移走或改名，下一轮会重新扫描。")
        return FolderError("找不到共享文件夹，请检查路径里的服务器名、共享名和文件夹。")
    if status in IN_USE:
        return FolderError("文件正被其他人打开，下一轮会重试。")
    if isinstance(exc, SMBOSError):
        reason = f"状态 {status:#x}"  # A server answer that has no message of its own yet.
    elif isinstance(exc, (OSError, ValueError, SMBConnectionClosed)):
        return FolderError("连不上共享盘服务器或等待超时，请检查服务器到文件服务器的网络（端口 445）。")
    else:
        # The class and status tell an administrator what happened without the server log.
        reason = type(exc).__name__ + (f"，状态 {status:#x}" if status else "")
    return FolderError(f"读取共享文件夹失败（{reason}），请稍后重试或检查账号权限。")


class ShareClient:
    """Lists and reads one shared folder. The account travels with every call, as a DFS path may lead elsewhere."""

    def __init__(self, config):
        check_config(config, SHARE_AUTH)
        self.config = config
        self.root = config["path"]
        self.unreadable = []
        # This client's own connections. Nothing pooled belongs to another library or an earlier password.
        self.pool = {}
        # The library gives up on a silent server after two receive timeouts, ten minutes each by default.
        # That would hold the one folder scheduler thread for a fifth of an hour per request.
        os.environ.setdefault("SMB_EXPERIMENTAL_TRANSPORT_RECEIVE_TIMEOUT", "120")

    def close(self):
        if smb is not None and self.pool:
            try:
                smb.reset_connection_cache(fail_on_error=False, connection_cache=self.pool)
            except Exception:
                pass
            self.pool = {}

    def _options(self):
        """Only what smbclient's get_smb_tree takes; it has no timeout for a single request."""
        return {"username": self.config["username"], "password": self.config["secret"], "connection_cache": self.pool}

    def listing(self, provider, folder, checkpoint=lambda: None):
        """Every file under the folder: the root's files first, then each subfolder's in name order."""
        wanted = folder.replace("/", "\\").casefold()
        result, pending, seen = {}, [self.root], 0
        while pending:
            directory = pending.pop()
            relative = directory[len(self.root):].strip("\\")
            name = relative.casefold()
            if wanted and name and not (name == wanted or wanted.startswith(name + "\\") or name.startswith(wanted + "\\")):
                continue  # Beside the chosen subfolder, so nothing below it is in scope.
            checkpoint()
            try:
                with _library().scandir(directory, **self._options()) as entries:
                    children = sorted(entries, key=lambda entry: entry.name.casefold())
            except Exception as exc:
                if directory == self.root:
                    raise _failure(exc) from None
                self.unreadable.append(relative)
                continue
            folders = []
            for entry in children:
                info = entry.smb_info
                linked = info.file_attributes & REPARSE_POINT and info.ea_size in LINKS
                if linked or any(ord(c) < 32 for c in entry.name):
                    continue
                if info.file_attributes & DIRECTORY:
                    folders.append(directory + "\\" + entry.name)
                    continue
                path = directory + "\\" + entry.name
                relative_path = path[len(self.root) + 1:]
                if wanted and not relative_path.casefold().startswith(wanted + "\\"):
                    continue
                seen += 1
                if seen > MAX_ITEMS:
                    raise FolderError("共享文件夹内的文件超过两万个，请填写子文件夹路径缩小范围。")
                key = _hash(SHARE, relative_path.casefold())
                size = info.end_of_file
                result[key] = RemoteFile(key, path, entry.name, relative_path.replace("\\", "/"),
                                         _hash(entry.name, _mtime_ns(info.last_write_time), size), size, None)
            pending.extend(reversed(folders))
        return result

    def notice(self):
        """Which subfolders could not be read; empty when the listing is complete."""
        if not self.unreadable:
            return ""
        first = self.unreadable[0].replace("\\", "/")
        return f"有 {len(self.unreadable)} 个子文件夹无法读取（例如 {first}），请检查账号权限。"

    def content(self, file):
        file.check_size(file.size)
        try:
            with _library().open_file(file.identifier, mode="rb", **self._options()) as stream:
                raw = stream.read(file.max_bytes + 1)
        except Exception as exc:
            raise _failure(exc, reading=True) from None
        if not _usable(file, "application/octet-stream", raw):
            file.check_size(len(raw))
            raise FolderError("文件为空或在读取时发生了变化，下一轮会重试。")
        return raw
