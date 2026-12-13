"""Microsoft sign-in for the Teams「本人账号」channel, through the AIX `teams` command line.

The site channel is restricted to the configured account. A personal session uses a private CLI
home keyed by its server-generated UUID and pins the Microsoft identity verified at sign-in.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from django.conf import settings

logger = logging.getLogger(__name__)

LOGIN_WAIT = 5 * 60           # `teams auth login` gives up after 5 minutes
CODE_WAIT = 60                # seconds for the login to print its code
LOCK_STALE = LOGIN_WAIT + 60  # seconds before a lock left by a dead sign-in is ignored
OWNER_CHECK_EVERY = 600       # seconds a signed-in owner is trusted before asking Microsoft again
SIGNIN_CHECK_EVERY = 30       # seconds to wait before asking again while nobody is signed in
EXIT_AUTH = 3                 # the CLI's exit code for "not signed in"
SIGNED_OUT_CODES = ("REAUTH_REQUIRED", "AUTH_FAILED", "AUTH_MISSING")
DEFAULT_URL = "https://login.microsoft.com/device"
# The login prints text when run as `teams auth login`; JSON is accepted too.
CODE_RE = re.compile(r'(?:Enter this code when prompted:|"user_code"\s*:\s*")\s*([A-Za-z0-9-]{4,32})')
URL_RE = re.compile(r'(?:manual URL:|"verification_uri"\s*:\s*")\s*(https://[^\s")]+)')
# These would move the CLI's files out of its own folder, or swap in another session.
DROP_ENV = ("AIX_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME",
            "TEAMS_TOKEN", "OUTLOOK_TOKEN")
LOGIN_ENV = {"AITOOLS_MS_SYSTEM_BROWSER": "1", "BROWSER": "/bin/true"}   # 无界面：打印登录码，不开浏览器
PAGE = "站点配置 → Teams 共用账号"
MISSING = "未安装 teams 命令行：镜像构建时没能从 Artifactory 下载（见 docs/teams-chat.md）。"


class SignInError(Exception):
    """一句话说明，可以直接给站点管理员看。"""


class NotSignedIn(SignInError):
    pass


class CliError(SignInError):
    """The CLI answered with an error. `code` is its error_code, e.g. RATE_LIMITED."""

    def __init__(self, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.code, self.retryable = code, retryable


_personal = ContextVar("teams_personal_session", default=None)


@contextlib.contextmanager
def personal_session(session_key):
    """Use a per-connection CLI home. Only pass keys from the authenticated user's DB row."""
    key = UUID(str(session_key))
    if not key.int:
        raise ValueError("Invalid Teams session key")
    token = _personal.set(key)
    try:
        yield
    finally:
        _personal.reset(token)


def home() -> Path:
    root = Path(settings.TEAMS_OWNER_HOME)
    key = _personal.get()
    if key is None:
        return root
    directory = root / "personal" / key.hex
    if directory.parent.is_symlink() or directory.is_symlink():
        raise SignInError("Teams 个人登录目录无效。")
    return directory


def owner() -> str:
    if _personal.get():
        return identity_file().get("account", "")
    return (settings.TEAMS_OWNER_EMAIL or "").strip().lower()


def _command(*args):
    binary = settings.TEAMS_CLI
    # A .py stand-in (tests) runs under this Python, which also works on Windows.
    head = [sys.executable, binary] if binary.endswith(".py") else [binary]
    return [*head, *args]


def installed() -> bool:
    binary = settings.TEAMS_CLI
    return Path(binary).is_file() if ("/" in binary or os.sep in binary) else bool(shutil.which(binary))


def cli_env(extra=None) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in DROP_ENV}
    directory = home()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    env.update(extra or {})
    env["HOME"] = str(directory)
    if _personal.get():
        env.pop("FOS_TEAMS_OWNER_EMAIL", None)
        env["USERPROFILE"] = str(directory)
        env["APPDATA"] = str(directory / "AppData" / "Roaming")
        env["LOCALAPPDATA"] = str(directory / "AppData" / "Local")
    return env


def _answer(text: str):
    """The CLI's JSON answer: all of stdout, or its last JSON line."""
    text = (text or "").strip()
    for chunk in [text, *reversed(text.splitlines())]:
        if chunk.startswith("{"):
            with contextlib.suppress(ValueError):
                return json.loads(chunk)
    return None


def run(*args, timeout=60):
    """`teams --agent <args>`; the answer's "data", or a SignInError. Pass values as --flag=value."""
    if not installed():
        raise SignInError(MISSING)
    if _personal.get() and args[:2] not in (("auth", "status"), ("auth", "logout"), ("user", "me")):
        # A CLI session can still exist after another process revoked this connection.
        identity()
    name = " ".join(a for a in args[:2] if not a.startswith("-"))
    try:
        # argv list, no shell: message text is one argument, never interpreted.
        done = subprocess.run(_command("--agent", *args), env=cli_env(), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except OSError as exc:
        raise SignInError("teams 命令行无法运行（%s）。" % type(exc).__name__) from None
    except subprocess.TimeoutExpired:
        raise CliError("TIMEOUT", "teams %s 在 %d 秒内没有应答" % (name, timeout)) from None
    answer = _answer(done.stdout) or _answer(done.stderr) or {}
    if answer.get("status") == "success" and done.returncode == 0:
        return answer.get("data")
    code = str(answer.get("error_code") or "ERROR")
    message = str(answer.get("error_message") or done.stderr.strip()[-300:] or "exit status %d" % done.returncode)
    if code in SIGNED_OUT_CODES or done.returncode == EXIT_AUTH:
        if _personal.get():
            _remove(_path("owner.json"))
        raise not_signed_in()
    if code == "POLICY_BLOCKED" or "AADSTS53003" in message:
        raise SignInError("Microsoft 拒绝了这个网络（条件访问，AADSTS53003）：登录只能在公司网络内完成。")
    if _personal.get():
        # Some CLI errors echo arguments or authentication details.
        message = "请求失败，请稍后重试。"
    raise CliError(code, "teams %s：%s" % (name, message.strip()), bool(answer.get("retryable")))


def not_signed_in():
    if _personal.get():
        return NotSignedIn("请在个人设置中登录 Microsoft Teams。")
    return NotSignedIn("尚未登录 Microsoft：请在%s页用 %s 登录" % (PAGE, owner() or "配置的账号"))


def _path(name: str) -> Path:
    return home() / name


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(value, fh)
    os.replace(tmp, path)   # mkstemp made it 0600


def _read_json(path: Path):
    try:
        with open(path, encoding="utf-8") as fh:
            value = json.load(fh)
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _remove(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)


def _iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _personal_identity(value):
    """Require both the Entra ID and account from the authenticated 'user me' response."""
    try:
        object_id = UUID(str(value.get("object_id")))
    except ValueError:
        return {}
    account = value.get("account")
    if not object_id.int or not isinstance(account, str) or not re.fullmatch(r"[^@\s]+@[^@\s]+", account):
        return {}
    return {"account": account.strip().lower(), "name": value.get("name"), "object_id": str(object_id)}


def identity_file():
    """Read the identity pinned by a verified sign-in in the current CLI home."""
    value = _read_json(_path("owner.json")) or {}
    if _personal.get():
        return {} if _path(".revoked").exists() else _personal_identity(value)
    return value


def site_identity_file():
    """Keep the site's pairing scope stable even in a personal polling context."""
    token = _personal.set(None)
    try:
        return identity_file()
    finally:
        _personal.reset(token)


def pending():
    """The sign-in code waiting to be used (signin.json), or None."""
    info = _read_json(_path("signin.json"))
    if info and str(info.get("expires_at", "")) > _iso(time.time()) and not (_personal.get() and _path(".revoked").exists()):
        return info
    return None


def last_result():
    """How the last sign-in ended: {"at", "ok", "message"}, or None."""
    if _personal.get() and _path(".revoked").exists():
        return None
    return _read_json(_path("last-signin.json"))


def _account(me: dict):
    for key in ("mail", "userPrincipalName", "email", "upn"):
        value = str(me.get(key) or "").strip().lower()
        if "@" in value:
            return value
    return None


def version():
    """What `teams --version` prints, or None."""
    try:
        done = subprocess.run(_command("--version"), env=cli_env(), stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return (done.stdout or "").strip()[:40] or None


def status():
    """Report the current account and pending code. Invalidate a personal login on identity drift."""
    return _status()


def _status(*, finishing=False):
    info = {"installed": installed(), "version": None, "signed_in": False, "account": None, "name": None,
            "object_id": None, "owner": owner() or None, "signin": pending()}
    if not info["installed"]:
        return info
    personal = _personal.get()
    recorded = identity_file() if personal else None
    if personal and not finishing and not recorded:
        return info
    try:
        if not personal:
            info["version"] = version()
        state = run("auth", "status") or {}
        if not isinstance(state, dict) or not (state.get("authenticated") or state.get("refreshable")) or state.get("rt_dead"):
            if recorded:
                _remove(_path("owner.json"))
            return info
        me = run("user", "me") or {}
    except SignInError as exc:
        info["error"] = str(exc)
        return info
    me = me.get("user", me) if isinstance(me, dict) else {}
    if not isinstance(me, dict):
        me = {}
    who = {"account": _account(me), "name": me.get("displayName"), "object_id": me.get("id")}
    if personal:
        who = _personal_identity(who)
        if not who or (recorded and any(who[k] != recorded[k] for k in ("account", "object_id"))):
            _remove(_path("owner.json"))
            info["error"] = "Microsoft 登录身份无效或已变更，请退出后重新登录。"
            return info
        if _path(".revoked").exists():
            return info
    info.update(signed_in=True, **who)
    return info


_checked = {"account": None, "at": 0.0, "identity": {}}


def identity(fresh=False):
    """The signed-in owner: {"account", "name", "object_id"}. NotSignedIn while nobody is, or someone else is."""
    if _personal.get():
        # Read the pinned ID on every poll so logout in another process applies immediately.
        # The marker's mtime replaces the site channel's process-local cache.
        current = identity_file()
        if not current:
            raise not_signed_in()
        if not fresh:
            with contextlib.suppress(OSError):
                if time.time() - _path("owner.json").stat().st_mtime < OWNER_CHECK_EVERY:
                    return current
        state = status()
        if state.get("error"):
            raise SignInError(state["error"])
        if not state["signed_in"] or current != identity_file():
            raise not_signed_in()
        with contextlib.suppress(OSError):
            os.utime(_path("owner.json"), None)
        return current
    want = owner()
    if not want:
        raise SignInError("尚未配置共用账号通道的登录账号：请在站点设置里添加 FOS_TEAMS_OWNER_EMAIL。")
    if not fresh and _checked["account"]:
        if _checked["account"] == want and time.time() - _checked["at"] < OWNER_CHECK_EVERY:
            return dict(_checked["identity"])
    elif not fresh and time.time() - _checked["at"] < SIGNIN_CHECK_EVERY:
        raise not_signed_in()
    state = status()
    if state.get("error"):
        raise SignInError(state["error"])
    if not state["signed_in"]:
        _checked.update(account=None, at=time.time(), identity={})
        raise not_signed_in()
    if state["account"] != want:
        sign_out()
        logger.info("signed in as another account: signed out")
        raise SignInError("当前登录的是 %s，不是配置的 %s：已退出，请用 %s 重新登录。"
                          % (state["account"] or "未知账号", want, want))
    _checked.update(account=want, at=time.time(), identity={
        "account": want, "name": state["name"], "object_id": state["object_id"]})
    _write_json(_path("owner.json"), _checked["identity"])
    return dict(_checked["identity"])


def sign_out():
    """End the session and take the recorded owner away."""
    if _personal.get():
        # Invalidate before waiting. The login worker may be in another web process.
        _write_json(_path(".revoked"), {})
        _remove(_path("owner.json"))
        _remove(_path("signin.json"))
    running = _current_worker()
    proc, worker = running.get("proc"), running.get("thread")
    if proc is not None and proc.poll() is None:
        _stop(proc)
    if worker is not None and worker.is_alive() and worker is not threading.current_thread():
        worker.join(60)   # a login that was still waiting ends first, so its result is taken down with the rest
    if not _personal.get():
        _checked.update(account=None, at=0.0, identity={})
    if installed():
        with contextlib.suppress(SignInError):
            run("auth", "logout")
        try:
            state = run("auth", "status") or {}
        except SignInError:
            state = {}
        if not _personal.get() and isinstance(state, dict) and (state.get("authenticated") or state.get("refreshable")):
            forget()
    if _personal.get():
        forget()
    _remove(_path("signin.json"))
    _remove(_path("owner.json"))
    _remove(_path("last-signin.json"))


def forget():
    """Delete the CLI's own folders under the home (session, cache): nothing is left to use."""
    for name in (".aix", ".cache"):
        shutil.rmtree(_path(name), ignore_errors=True)
    _remove(_path("signin.json"))


def parse_login(text):
    """(user_code, verification_uri) from what `teams auth login` printed, or None."""
    code = CODE_RE.search(text or "")
    if not code:
        return None
    url = URL_RE.search(text)
    uri = url.group(1) if url else DEFAULT_URL
    host = (urlsplit(uri).hostname or "").lower()
    if not (host == "microsoft.com" or host.endswith((".microsoft.com", ".microsoftonline.com"))):
        uri = DEFAULT_URL   # 只会把人带到微软
    return code.group(1), uri


def _take_lock():
    """The login lock, or None when another sign-in is running."""
    home().mkdir(mode=0o700, parents=True, exist_ok=True)
    path = _path(".login.lock")
    for _ in range(2):
        try:
            return os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime < LOCK_STALE:
                    return None
            except OSError:
                return None
            _remove(path)   # left behind by a sign-in that died
    return None


def _release(fd) -> None:
    if fd is not None:
        with contextlib.suppress(OSError):
            os.close(fd)
        _remove(_path(".login.lock"))


def _reader(stream, chunks) -> None:
    with contextlib.suppress(OSError, ValueError):   # the pipe closed under us: the login is over
        for chunk in iter(lambda: stream.read1(4096), b""):
            chunks.put(chunk.decode("utf-8", "replace"))
    chunks.put(None)


def _stop(proc) -> None:
    with contextlib.suppress(OSError, ValueError):
        proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=10)
    with contextlib.suppress(OSError, ValueError):
        proc.stdout.close()


_starting = threading.Lock()
_running: dict = {}
_personal_workers: dict[Path, dict] = {}


def _current_worker():
    return _personal_workers.get(home(), {}) if _personal.get() else _running


def start():
    """Start a sign-in in the background. The code, as written to signin.json."""
    personal = _personal.get()
    if not personal and not owner():
        raise SignInError("尚未配置登录账号：请先在站点设置里添加 FOS_TEAMS_OWNER_EMAIL。")
    if not installed():
        raise SignInError(MISSING)
    # Personal sign-ins already use separate on-disk locks, so a slow login cannot
    # block a different user waiting for their own device code.
    with contextlib.nullcontext() if personal else _starting:
        fd = _take_lock()
        if fd is None:
            info = pending()
            if info:
                return info
            raise SignInError("登录正在进行，请稍后刷新页面。")
        if personal:
            if identity_file():
                _release(fd)
                raise SignInError("已登录 Teams，切换账号前请先退出。")
            if _path(".revoked").exists():
                _release(fd)
                raise not_signed_in()
            _remove(_path("last-signin.json"))
            forget()
        try:
            proc = subprocess.Popen(_command("auth", "login"), env=cli_env(LOGIN_ENV), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError:
            _release(fd)
            raise SignInError("teams 命令行无法运行。") from None
        started, chunks, seen, found = time.time(), queue.Queue(), "", None
        threading.Thread(target=_reader, args=(proc.stdout, chunks), daemon=True).start()
        while time.time() < started + CODE_WAIT:
            try:
                chunk = chunks.get(timeout=1)
            except queue.Empty:
                if found:
                    break   # the code is out and nothing more came
                continue
            if chunk is None:
                break
            seen += chunk
            found = parse_login(seen)
            if found and URL_RE.search(seen):
                break
        if not found or (personal and _path(".revoked").exists()):
            _stop(proc)
            _release(fd)
            if personal:
                forget()
            raise SignInError("teams auth login 没有给出登录码，请重新开始。")
        code, uri = found
        until = _iso(started + LOGIN_WAIT)
        message = ("请在 Microsoft 登录页输入设备码并登录自己的工作账号。" if personal else
                   "打开 %s，输入 %s，用 %s 登录。登录码 %s UTC 前有效。" % (uri, code, owner(), until[11:16]))
        info = {"user_code": code, "verification_uri": uri, "expires_at": until, "expires_in": LOGIN_WAIT,
                "message": message}
        _write_json(_path("signin.json"), info)
        # Pass just the session key into the worker, never the request or its context.
        running = _personal_workers.setdefault(home(), {}) if personal else _running
        running["proc"] = proc
        running["thread"] = threading.Thread(target=_finish_for_session, args=(personal, proc, chunks, fd, seen), daemon=True)
        running["thread"].start()
        return info


def _finish_for_session(key, *args):
    with personal_session(key) if key else contextlib.nullcontext():
        _finish(*args)


def _finish(proc, chunks, fd, seen) -> None:
    """Wait for the login to end, keep it only if it is the owner's, take the code down."""
    deadline = time.time() + LOGIN_WAIT + 30
    try:
        while True:   # drain the output, or the CLI blocks on a full pipe
            try:
                chunk = chunks.get(timeout=max(0.1, deadline - time.time()))
            except queue.Empty:
                break
            if chunk is None or time.time() > deadline:
                break
            seen = (seen + chunk)[-2000:]
        _stop(proc)
        try:
            if _personal.get():
                state = _status(finishing=True)
                if state.get("error"):
                    raise SignInError(state["error"])
                if not state.get("signed_in"):
                    raise not_signed_in()
                who = _personal_identity(state)
                if not who or _path(".revoked").exists():
                    raise not_signed_in()
                _write_json(_path("owner.json"), who)
            else:
                who = identity(fresh=True)
            ok, message = True, "已登录为 %s。" % who["account"]
        except NotSignedIn:
            ok, message = False, "登录码 5 分钟内未使用，或登录失败。请重新开始。"
            if "AADSTS53003" in seen:
                message = "Microsoft 拒绝了这个网络（AADSTS53003）：请在公司网络内登录。"
        except SignInError as exc:
            ok, message = False, str(exc)
        if _personal.get() and not ok:
            forget()
        _write_json(_path("last-signin.json"), {"at": _iso(time.time()), "ok": ok, "message": message})
        logger.info("Teams sign-in completed: %s", "ok" if ok else "failed")
    finally:
        _remove(_path("signin.json"))
        if _personal.get():
            _personal_workers.pop(home(), None)
            if _path(".revoked").exists():
                forget()
                _remove(_path("owner.json"))
                _remove(_path("last-signin.json"))
        else:
            _running.clear()
        _release(fd)


def wait(timeout=None):
    """Block until the sign-in started here has ended. How it ended (last_result())."""
    worker = _current_worker().get("thread")
    if worker:
        worker.join(timeout)
    return last_result()


def list_chats():
    """[{"id", "name", "type"}] of the signed-in account's recent chats, for the page that picks what to watch."""
    data = run("chat", "list", "--limit=50")
    if not isinstance(data, list):
        keys = ("chats", "items", "value") if isinstance(data, dict) else ()
        data = next((data[k] for k in keys if isinstance(data.get(k), list)), [])
    found = []
    for row in data:
        if not isinstance(row, dict):
            continue
        chat = str(row.get("id") or row.get("chatId") or "")
        if chat and chat not in [item["id"] for item in found]:
            found.append({"id": chat, "name": str(row.get("topic") or row.get("displayName") or row.get("title") or "（无名称）"),
                          "type": str(row.get("chatType") or row.get("type") or "chat")})
    return found
