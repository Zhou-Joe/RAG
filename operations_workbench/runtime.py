"""Private, module-scoped source configuration. Never modify process environment."""

import json
import os
import tempfile
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.core.files import locks
from dotenv import dotenv_values
from dotenv.parser import parse_stream

ORACLE_KEYS = (
    "DOWNTIME_DB_HOST", "DOWNTIME_DB_PORT", "DOWNTIME_DB_SERVICE",
    "DOWNTIME_DB_USER", "DOWNTIME_DB_PASSWORD", "DOWNTIME_DB_DRIVER",
    "DOWNTIME_DB_TNS_ALIAS", "DOWNTIME_TNS_NAME", "DOWNTIME_DB_TNS",
)
SPLUNK_KEYS = (
    "SPLUNK_HOST", "SPLUNK_PORT", "SPLUNK_USER", "SPLUNK_PASSWORD",
)
SPLUNK_TLS_KEYS = ("SPLUNK_CERT_SHA256", "SPLUNK_CA_BUNDLE")
CONNECTION_KEYS = frozenset((*ORACLE_KEYS, *SPLUNK_KEYS, *SPLUNK_TLS_KEYS))


def project_root():
    return Path(settings.BASE_DIR) if settings.configured else Path(__file__).resolve().parents[1]


def dotenv_path():
    return project_root() / ".env"


def runtime_dir():
    directory = os.getenv("OPERATIONS_RUNTIME_DIR")
    if settings.configured:
        directory = getattr(settings, "OPERATIONS_RUNTIME_DIR", None) or directory
    return Path(directory or project_root() / ".runtime" / "operations-workbench")


@lru_cache(maxsize=2)
def _load(path, version, dotenv=False):
    try:
        if dotenv:
            return dotenv_values(path, interpolate=False)
        values = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    return values if isinstance(values, dict) else {}


def _values(path, *, dotenv=False):
    try:
        info = path.stat()
    except OSError:
        return {}
    return _load(path, (info.st_ino, info.st_mtime_ns, info.st_size), dotenv)


def option(name, default=""):
    override = os.getenv("OPERATIONS_" + name)
    if override is not None:
        return override
    if name == "JAVA_HOME":
        return os.getenv(name, default)
    if name in CONNECTION_KEYS:
        saved = _values(dotenv_path(), dotenv=True).get(name)
        if saved is not None:
            return saved
    return _values(runtime_dir() / ".env.connections").get(name, default)


def save_connection_options(updates):
    """Replace only the selected connection keys, preserving other .env settings."""
    if not updates:
        return
    if updates.keys() - CONNECTION_KEYS:
        raise ValueError("Unknown operations connection setting")
    if any("\r" in value or "\n" in value or "\x00" in value for value in updates.values()):
        raise ValueError("Invalid operations connection setting")

    path = dotenv_path()
    lock_path = path.with_name(".env.operations.lock")
    with os.fdopen(os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600), "rb+") as lock:
        if not locks.lock(lock, locks.LOCK_EX):
            raise OSError("Could not lock operations settings")
        try:
            source = path.open(encoding="utf-8", newline="")
        except FileNotFoundError:
            original = ""
        else:
            with source:
                original = "".join(
                    item.original.string for item in parse_stream(source)
                    if item.key not in updates
                )
        staged = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent,
            prefix=".env.operations.", delete=False,
        )
        try:
            with staged:
                staged.write(original)
                if original and not original.endswith("\n"):
                    staged.write("\n")
                for name, value in updates.items():
                    quoted = value.replace("\\", "\\\\").replace("'", "\\'")
                    staged.write(f"{name}='{quoted}'\n")
            os.replace(staged.name, path)
        finally:
            Path(staged.name).unlink(missing_ok=True)
