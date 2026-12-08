"""运维数据工作台的只读连接凭据（站点配置页填写，页面仅站点管理员可打开）。

凭据保存在工作台的私有运行目录（``<OPERATIONS_RUNTIME_DIR>/.env.connections``），
与 ``operations_workbench.runtime.option()`` 读的是同一份文件，因此不必重启也即时
生效（runtime 按文件 stat 缓存）。凭据不进 SiteConfig、不回显：页面只读回非秘密字
段和「已配置」状态，秘密输入框留空表示保持已存值。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from django.conf import settings

FILE_NAME = ".env.connections"
SPLUNK_FIELDS = ("SPLUNK_HOST", "SPLUNK_PORT", "SPLUNK_USER", "SPLUNK_PASSWORD")

_HOST = re.compile(r"[a-zA-Z0-9.-]{1,255}")
_SERVICE = re.compile(r"[A-Za-z0-9._-]{1,120}")
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")


def runtime_dir() -> Path:
    return Path(settings.OPERATIONS_RUNTIME_DIR)


def load() -> dict:
    try:
        values = json.loads((runtime_dir() / FILE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(values, dict):
        return {}
    return {key: value for key, value in values.items() if isinstance(key, str) and isinstance(value, str)}


def save(values: dict) -> None:
    directory = runtime_dir()
    directory.mkdir(parents=True, exist_ok=True)
    temp = directory / (FILE_NAME + ".tmp")
    temp.write_text(json.dumps(values, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, directory / FILE_NAME)


def status() -> dict:
    """给站点配置页的状态视图；绝不返回密码本身。"""
    values = load()
    return {
        "splunk": {
            "configured": all(values.get(key) for key in SPLUNK_FIELDS),
            "host": values.get("SPLUNK_HOST", ""), "port": values.get("SPLUNK_PORT", ""),
            "user": values.get("SPLUNK_USER", ""), "password": bool(values.get("SPLUNK_PASSWORD")),
            "fingerprint": values.get("SPLUNK_CERT_SHA256", ""),
        },
        # Maximo／停机共用的 Oracle 只读连接；主机、端口、服务名有出厂默认，可留空。
        "oracle": {
            "configured": bool(values.get("DOWNTIME_DB_USER") and values.get("DOWNTIME_DB_PASSWORD")),
            "user": values.get("DOWNTIME_DB_USER", ""),
            "host": values.get("DOWNTIME_DB_HOST", ""), "port": values.get("DOWNTIME_DB_PORT", ""),
            "service": values.get("DOWNTIME_DB_SERVICE", ""),
            "password": bool(values.get("DOWNTIME_DB_PASSWORD")),
        },
    }


def apply_form(post) -> tuple[bool, str]:
    """应用「站点配置 → 运维数据工作台」表单；返回 (是否成功, 提示)。

    整个来源全部留空 = 不改动该来源；密码留空 = 保留已存密码（除非该来源还没有密
    码）。Oracle 的主机/端口/服务名留空 = 恢复出厂默认。未知键（如 SPLUNK_CA_BUNDLE、
    停机快照相关键）原样保留。
    """
    values = load()
    errors = []

    def text(name: str) -> str:
        return (post.get(name) or "").strip()

    def host(name: str, label: str) -> str:
        raw = text(name)
        if raw and not _HOST.fullmatch(raw):
            errors.append(f"{label}地址无效，只能是主机名或 IP。")
            return ""
        return raw

    def port(name: str, label: str) -> str:
        raw = text(name)
        if raw and (not raw.isdigit() or not 1 <= int(raw) <= 65535):
            errors.append(f"{label}端口无效。")
            return ""
        return raw

    # ---- Splunk：地址、端口、账号必须齐全；密码可沿用已存的 ----
    splunk_host, splunk_port = host("splunk_host", "Splunk"), port("splunk_port", "Splunk")
    splunk_user, splunk_password = text("splunk_user"), text("splunk_password")
    if splunk_host or splunk_port or splunk_user or splunk_password:
        if not (splunk_host and splunk_port and splunk_user):
            errors.append("Splunk 需要填写地址、端口和只读账号。")
        elif not splunk_password and not values.get("SPLUNK_PASSWORD"):
            errors.append("Splunk 需要填写只读账号密码。")
        else:
            values.update({
                "SPLUNK_HOST": splunk_host, "SPLUNK_PORT": splunk_port, "SPLUNK_USER": splunk_user,
                "SPLUNK_PASSWORD": splunk_password or values["SPLUNK_PASSWORD"],
            })
        if text("splunk_cert_clear") == "1":
            values.pop("SPLUNK_CERT_SHA256", None)
        else:
            fingerprint = re.sub(r"[\s:]", "", text("splunk_fingerprint")).lower()
            if fingerprint and not _FINGERPRINT.fullmatch(fingerprint):
                errors.append("Splunk 证书指纹须为 64 位 SHA-256（可带冒号或空格）。")
            elif fingerprint:
                values["SPLUNK_CERT_SHA256"] = fingerprint

    # ---- Maximo／Oracle：出厂默认的主机、端口、服务名可覆盖 ----
    oracle_user, oracle_password = text("oracle_user"), text("oracle_password")
    oracle_host, oracle_port = host("oracle_host", "Maximo"), port("oracle_port", "Maximo")
    oracle_service = text("oracle_service")
    if oracle_service and not _SERVICE.fullmatch(oracle_service):
        errors.append("Maximo 服务名无效。")
        oracle_service = ""
    if oracle_user or oracle_password or oracle_host or oracle_port or oracle_service:
        if not oracle_user:
            errors.append("Maximo 需要填写只读账号。")
        elif not oracle_password and not values.get("DOWNTIME_DB_PASSWORD"):
            errors.append("Maximo 需要填写只读账号密码。")
        else:
            values["DOWNTIME_DB_USER"] = oracle_user
            values["DOWNTIME_DB_PASSWORD"] = oracle_password or values["DOWNTIME_DB_PASSWORD"]
            for key, value in (("DOWNTIME_DB_HOST", oracle_host), ("DOWNTIME_DB_PORT", oracle_port),
                               ("DOWNTIME_DB_SERVICE", oracle_service)):
                if value:
                    values[key] = value
                else:
                    values.pop(key, None)  # 留空 = 回到出厂默认

    if errors:
        return False, errors[0]
    save(values)
    return True, "运维数据工作台连接已保存；工作台页面探测即可验证。"
