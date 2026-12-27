"""
Django settings for FOS_RAG project.

复用上层 MedicalAgent/.venv（Django 6.0 + LangChain + ChromaDB 等）。
独立的 SQLite 数据库、独立端口运行，与父项目互不干扰。
"""
from __future__ import annotations

import os
import json
import mimetypes
from pathlib import Path

from dotenv import load_dotenv

# 项目根目录（FOS_RAG/）
BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / ".env")

# 部署数据根目录：比赛工作站把 /data 挂进容器（唯一可持久化路径）。
# 本地开发不设 FOS_DATA_DIR → 一切照旧落在项目根。
DATA_ROOT = Path(os.environ["FOS_DATA_DIR"]) if os.environ.get("FOS_DATA_DIR") else BASE_DIR
DESKTOP_RELEASE_DIR = Path(os.environ.get("ENGENIE_DESKTOP_RELEASE_DIR") or (
    DATA_ROOT / "desktop-releases" if os.environ.get("FOS_DATA_DIR") else BASE_DIR / "desktop" / "release"))
# 运维数据工作台的私有运行目录（.env.connections、停机快照、JDBC 环境）。容器只持久化
# /data；本地不设 FOS_DATA_DIR 时保持原 BASE_DIR/.runtime/operations-workbench 约定。
OPERATIONS_RUNTIME_DIR = Path(os.environ.get("OPERATIONS_RUNTIME_DIR") or (
    DATA_ROOT / "operations-workbench" if os.environ.get("FOS_DATA_DIR")
    else BASE_DIR / ".runtime" / "operations-workbench"))

# 平台把应用挂在 /uc<NN>/ 下（Caddy 剥前缀后转发）；Django 生成 URL 时带上前缀。
FORCE_SCRIPT_NAME = os.environ.get("APP_BASE_PATH") or None

# The bot secret is supplied only to the dedicated Teams process.
TEAMS_TENANT_ID = os.environ.get("FOS_TEAMS_TENANT_ID", "").strip()
TEAMS_APP_ID = os.environ.get("FOS_TEAMS_APP_ID", "").strip()
TEAMS_GROUP_KBS = tuple(s.strip() for s in os.environ.get("FOS_TEAMS_GROUP_KBS", "").split(",") if s.strip())
# Teams 回答带不带来源：开着时正文里有 [n] 编号、末尾列来源；设为 0 两者都不写。
TEAMS_SHOW_SOURCES = os.environ.get("FOS_TEAMS_SHOW_SOURCES", "1").strip().lower() in ("1", "true", "yes")


def _seconds(name: str, default: float) -> float:
    try:
        return max(1.0, float(os.environ.get(name, "") or default))
    except ValueError:
        return default


# 个人账号和共用账号都用 Teams 命令行。只有共用账号需要配置邮箱、初始清单和站点进度目录。
TEAMS_OWNER_EMAIL = os.environ.get("FOS_TEAMS_OWNER_EMAIL", "").strip().lower()
TEAMS_OWNER_NAME = os.environ.get("FOS_TEAMS_OWNER_NAME", "EnGenie").strip() or "EnGenie"
TEAMS_OWNER_POLL = _seconds("FOS_TEAMS_OWNER_POLL", 5)
TEAMS_OWNER_CHATS = os.environ.get("FOS_TEAMS_OWNER_CHATS", "").strip()  # 站点页面保存清单前的初始值
TEAMS_CLI = os.environ.get("FOS_TEAMS_CLI", "teams").strip() or "teams"
TEAMS_OWNER_HOME = Path(os.environ.get("FOS_TEAMS_OWNER_HOME") or (DATA_ROOT / "microsoft"))
TEAMS_OWNER_STATE = Path(os.environ.get("FOS_TEAMS_OWNER_STATE") or (DATA_ROOT / "teams-owner"))

# Deployment permission only. SiteConfig.wechat_enabled defaults to off.
WECHAT_ENABLED = os.environ.get("FOS_WECHAT_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")

LLM_EXTRA_BODY = json.loads(os.environ.get("LLM_EXTRA_BODY", "{}"))
LLM_MAX_CONCURRENT_ANSWERS = max(1, int(os.environ.get("LLM_MAX_CONCURRENT_ANSWERS", "2")))
LLM_MAX_OUTPUT_TOKENS = int(os.environ.get("LLM_MAX_OUTPUT_TOKENS", "16384"))
DIGEST_MAX_OUTPUT_TOKENS = int(os.environ.get("DIGEST_MAX_OUTPUT_TOKENS", "32768"))
TRACKER_MAX_OUTPUT_TOKENS = int(os.environ.get("TRACKER_MAX_OUTPUT_TOKENS", "32768"))

LOCAL_ONLY = os.environ.get("FOS_LOCAL_ONLY", "0").lower() in ("1", "true", "yes")
if LOCAL_ONLY:
    from .offline import install
    install()


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


SECRET_KEY = _env("DJANGO_SECRET_KEY", "fos-rag-dev-insecure-change-me")
DEBUG = _env("DJANGO_DEBUG", "True").lower() in ("1", "true", "yes")
ALLOWED_HOSTS = [h for h in _env("DJANGO_ALLOWED_HOSTS", "*").split(",") if h]
# Report links default to the app's external request address. Set once for tunnels/local access.
FEED_REPORT_PUBLIC_BASE = _env("FEED_REPORT_PUBLIC_BASE").rstrip("/")
# Opt in only behind a proxy that strips and sets these headers itself.
DJANGO_TRUST_PROXY_HEADERS = _env("DJANGO_TRUST_PROXY_HEADERS", "False").lower() in ("1", "true", "yes")
USE_X_FORWARDED_HOST = DJANGO_TRUST_PROXY_HEADERS
# MyID 单点登录（accounts/myid.py）：工作站门口登录后应用直接认人，不再有自己的登录页。
# 挂在 /uc<NN>/ 下（APP_BASE_PATH 有值）即默认开启；本地开发默认关闭，照旧用账号密码。
MYID_DOOR = _env("AIGAME_MYID", "1" if FORCE_SCRIPT_NAME else "0").lower() in ("1", "true", "yes")
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https") if DJANGO_TRUST_PROXY_HEADERS else None

INSTALLED_APPS = [
    "daphne",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # 本项目 app
    "accounts",
    "kb",
    "dashboard",
    "feedback",
]

MIDDLEWARE = [
    # 计时只旁观，放在最前面：后面的中间件和视图用了多久、其中数据库多久，给门口后面的队列检查看。
    "fos_rag.request_timing.RequestTiming",
    "fos_rag.local_middleware.LocalResourcePolicy",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "fos_rag.interface_language.InterfaceLocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "accounts.myid.MyIDMiddleware",
    "kb.personal_services.PersonalServiceMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
]

ROOT_URLCONF = "fos_rag.urls"

# The parser's limit is global. Apply Django's default per request in the upload
# handler so authenticated KB batches can contain any number of source files.
DATA_UPLOAD_MAX_NUMBER_FILES = None
FILE_UPLOAD_HANDLERS = [
    "kb.upload_handlers.DocumentUploadHandler",
    "django.core.files.uploadhandler.TemporaryFileUploadHandler",
]

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "accounts.context.user_department",
                "fos_rag.context_processors.app_base",
            ],
        },
    },
]

WSGI_APPLICATION = "fos_rag.wsgi.application"
ASGI_APPLICATION = "fos_rag.asgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": DATA_ROOT / "db.sqlite3",
        # 后台线程（文档流水线/追踪表抽取）与请求并发写：WAL 允许读写共存，
        # busy timeout 把偶发锁竞争从"报错"变成"等待"。
        # 60s：入库 worker 一跑就是一串写，20s 在批量上传时会被等满（上传 500）。
        # IMMEDIATE：事务一开始就取写锁。默认的 DEFERRED 在读到一半时别的连接提交过（网页进程
        # 对上定时调度器），再写就是 WAL 的快照冲突，直接报 database is locked，上面的超时不生效。
        "OPTIONS": {
            "timeout": 60,
            "transaction_mode": "IMMEDIATE",
            "init_command": "PRAGMA journal_mode=WAL;",
        },
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
     "OPTIONS": {"min_length": 6}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# 登录跳转也带平台前缀（否则 302 到站点根 → 代理报 "No app is mounted"）
LOGIN_REDIRECT_URL = (FORCE_SCRIPT_NAME or "") + "/"
LOGIN_URL = (FORCE_SCRIPT_NAME or "") + "/accounts/login/"
LOGOUT_REDIRECT_URL = (FORCE_SCRIPT_NAME or "") + "/accounts/login/"

LANGUAGE_CODE = "zh-hans"
LANGUAGES = [("zh-hans", "简体中文"), ("en", "English")]
LANGUAGE_COOKIE_NAME = "fos_language"
TIME_ZONE = "Asia/Shanghai"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]

# 平台前缀：{% static %} / {{ file.url }} 生成 /uc<NN>/… 地址；
# 服务路径不变（代理剥前缀后仍按 /static/ 命中）
STORAGES = {
    "default": {"BACKEND": "fos_rag.storages.PrefixedFileSystemStorage"},
    "staticfiles": {"BACKEND": "fos_rag.storages.PrefixedStaticFilesStorage"},
}

# Windows can register .mjs as text/plain, which browsers reject for modules.
mimetypes.add_type("application/javascript", ".mjs")

# 用户上传文件
MEDIA_URL = "/media/"
MEDIA_ROOT = DATA_ROOT / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# CSRF 信任来源（含 Cloudflare Tunnel）
CSRF_TRUSTED_ORIGINS = [
    o.strip() for o in _env(
        "CSRF_TRUSTED_ORIGINS",
        "http://localhost,http://127.0.0.1,https://*.trycloudflare.com",
    ).split(",") if o.strip()
]

# ============================================================
# RAG 配置（独立读取 .env，不依赖父项目 common.config）
# ============================================================
# OvisOCR3 OCR
OVISOCR_API_BASE = _env("OVISOCR_API_BASE", "http://localhost:8889/v1").rstrip("/")
OVISOCR_API_KEY = _env("OVISOCR_API_KEY", "")
OVISOCR_MODEL = _env("OVISOCR_MODEL", "ATH-MaaS/OvisOCR3")

# Embedding
EMBEDDING_BASE_URL = _env("EMBEDDING_BASE_URL", "").rstrip("/")
EMBEDDING_API_KEY = _env("EMBEDDING_API_KEY", "")
EMBEDDING_MODEL = _env("EMBEDDING_MODEL", "")
EMBEDDING_DIMENSIONS = int(_env("EMBEDDING_DIMENSIONS", "1024"))

# Rerank（重排序，/v1/rerank 兼容端点；站点配置 DB 优先，空值回退这里）。
# 注意：启用开关只在设置页（DB 布尔），.env 无法开启——避免"UI 关了又被 env 强开"的歧义。
RERANK_BASE_URL = _env("RERANK_BASE_URL", "").rstrip("/")
RERANK_API_KEY = _env("RERANK_API_KEY", "")
RERANK_MODEL = _env("RERANK_MODEL", "")

# LLM
LLM_BASE_URL = _env("LLM_BASE_URL", "").rstrip("/")
LLM_API_KEY = _env("LLM_API_KEY", "")
LLM_MODEL = _env("LLM_MODEL", "")
LLM_REASONING_EFFORT = _env("LLM_REASONING_EFFORT", "").strip().lower()
LLM_TEMPERATURE = float(_env("LLM_TEMPERATURE", "0.2"))

# 检索参数
KB_CHUNK_SIZE = int(_env("KB_CHUNK_SIZE", "800"))
KB_CHUNK_OVERLAP = int(_env("KB_CHUNK_OVERLAP", "150"))
KB_TOP_K = int(_env("KB_TOP_K", "5"))

# 数据目录
DATA_DIR = DATA_ROOT / "data"
CHROMA_ROOT = DATA_DIR / "chroma"       # 每个向量库一个子目录
MD_ROOT = DATA_DIR / "md"               # OCR 输出的 Markdown

# Maximum input count per embedding request; keep below local service limits.
EMBEDDING_BATCH_SIZE = int(_env("EMBEDDING_BATCH_SIZE", "16"))
WEMM_BATCH_SIZE = int(_env("WEMM_BATCH_SIZE", "4"))
WEMM_REQUEST_TIMEOUT = float(_env("WEMM_REQUEST_TIMEOUT", "180"))

PYODIDE_INDEX_URL = _env("PYODIDE_INDEX_URL", "/static/vendor/pyodide/" if LOCAL_ONLY else "https://cdn.jsdelivr.net/pyodide/v0.26.4/full/")

# Whole-turn bound (model + retrieval + tools), independent of socket timeouts.
QA_TURN_TIMEOUT = float(_env("QA_TURN_TIMEOUT", "240"))

# write_analysis 沙箱执行结果回报的等待上限（check_analysis 阻塞时长）
ANALYSIS_REPORT_TIMEOUT = float(_env("ANALYSIS_REPORT_TIMEOUT", "180"))

# Stage timings only: no document text, credentials or generated answer in logs.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"qa_stage": {"format": "{asctime} {levelname} {message}", "style": "{"}},
    "handlers": {"qa_stage": {"class": "logging.StreamHandler", "formatter": "qa_stage"}},
    "loggers": {"kb.teams_socket": {"handlers": ["qa_stage"], "level": "INFO", "propagate": False},
                "kb.teams_signin": {"handlers": ["qa_stage"], "level": "INFO", "propagate": False},
                "kb.wechat": {"handlers": ["qa_stage"], "level": "INFO", "propagate": False},
                "kb.teams_personal": {"handlers": ["qa_stage"], "level": "INFO", "propagate": False},
            "kb.teams_owner": {"handlers": ["qa_stage"], "level": "INFO", "propagate": False},
                "kb.ingestion.timing": {"handlers": ["qa_stage"], "level": "INFO", "propagate": False},
                "kb.search.timing": {"handlers": ["qa_stage"], "level": "INFO", "propagate": False},
                "kb.streaming": {"handlers": ["qa_stage"], "level": "INFO", "propagate": False}},
}
