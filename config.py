"""Настройки из .env, пути и мелкие утилиты."""
from __future__ import annotations

import hashlib
import html
import json
import logging
import math
import os
import re
import shutil
from array import array
from dotenv import load_dotenv
from pathlib import Path
from typing import Optional

from security import user_root, workspace_display_path, workspace_path


load_dotenv(override=True)  # .env важнее унаследованных переменных (нужно при перезапуске)

# Конфигурация (.env)
def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)

def env_num(name: str, default, lo=None, hi=None):
    """Неверное значение в .env не должно ронять бота: берём значение по умолчанию."""
    raw = env(name, "").strip()
    if not raw:
        return default
    try:
        value = type(default)(raw)
        if (lo is not None and value < lo) or (hi is not None and value > hi) or value != value:
            raise ValueError("вне диапазона")
        return value
    except ValueError as e:
        logging.getLogger("agent").warning("%s=%r не подходит (%s), использую %s", name, raw, e, default)
        return default

# числовые настройки: ключ -> (тип, минимум, максимум)
NUMERIC = {
    "CTX_SIZE": (int, 4096, 1_000_000), "MAX_NEW_TOKENS": (int, 256, 100_000),
    "TEMPERATURE": (float, 0, 5), "TOP_P": (float, 0, 1), "TOP_K": (int, 0, 1000), "MIN_P": (float, 0, 1),
    "PRESENCE_PENALTY": (float, -2, 2), "MAX_STEPS": (int, 1, 200), "TOOL_OUT_CHARS": (int, 500, 100_000),
    "LLM_TIMEOUT": (float, 30, 36000), "SANDBOX_CPUS": (float, 0.1, 256),
    "SANDBOX_IDLE_MINUTES": (float, 0, 100_000), "RAG_MIN_SCORE": (float, 0, 1), "RAG_MAX_CHARS": (int, 0, 20000),
    "SANDBOX_DISK_MB": (int, 100, 1_000_000), "SANDBOX_MAX_FILES": (int, 100, 1_000_000),
    "MIN_FREE_DISK_MB": (int, 0, 1_000_000),
}

def setting(name: str, default):
    _, lo, hi = NUMERIC[name]
    return env_num(name, default, lo, hi)

TOKEN = env("TELEGRAM_TOKEN")

def _ids(name: str) -> list[int]:
    return [int(x) for x in re.split(r"[,\s]+", env(name)) if x.strip()]

_allowed_list = _ids("ALLOWED_USER_IDS")

_admin_list = _ids("ADMIN_USER_IDS") or _allowed_list[:1]  # без ADMIN_USER_IDS админ — первый в списке

ADMINS = set(_admin_list)

ALLOWED = set(_allowed_list) | ADMINS

PRIMARY_ADMIN = (_admin_list or [0])[0]

KOBOLD = env("KOBOLD_URL", "http://127.0.0.1:5001").rstrip("/")

KOBOLD_KEY = env("KOBOLD_API_KEY")

CTX = setting("CTX_SIZE", 32768)

MAX_NEW = setting("MAX_NEW_TOKENS", 8192)  # модель думает в <think>: нужен запас

TEMP = setting("TEMPERATURE", 0.6)  # 0.6 — рекомендация карточки модели для кода

TOP_P = setting("TOP_P", 0.95)

TOP_K = setting("TOP_K", 20)

MIN_P = setting("MIN_P", 0.0)

PRESENCE = setting("PRESENCE_PENALTY", 0.0)

LLM_TIMEOUT = setting("LLM_TIMEOUT", 2400.0)

RAG_AUTO = env("RAG_AUTO", "1").lower() in ("1", "true", "yes")

RAG_MIN_SCORE = setting("RAG_MIN_SCORE", 0.45)

RAG_MAX_CHARS = setting("RAG_MAX_CHARS", 4000)

EMBED_QUERY_PREFIX = env("EMBED_QUERY_PREFIX").replace("\\n", "\n")

EMBED_DOC_PREFIX = env("EMBED_DOC_PREFIX").replace("\\n", "\n")

TOOL_MODE = env("TOOL_MODE", "native")  # native | text (text is diagnostic fallback)

MAX_STEPS = setting("MAX_STEPS", 24)

TOOL_OUT_CHARS = setting("TOOL_OUT_CHARS", 7000)

BASE = Path(__file__).resolve().parent

WORKSPACE = Path(env("WORKSPACE", str(BASE / "workspace"))).resolve()

DATA = Path(env("DATA_DIR", str(BASE / "data"))).resolve()

MCP_CONFIG = Path(env("MCP_CONFIG", str(BASE / "mcp_servers.json")))

def _version_fingerprint() -> str:
    digest = hashlib.sha1()
    for source in sorted(BASE.glob("*.py")):
        if not source.name.startswith("_"):
            digest.update(source.name.encode("utf-8"))
            digest.update(source.read_bytes())
    return digest.hexdigest()[:8]

VERSION = _version_fingerprint()  # отпечаток всех модулей приложения

OK_FILE = DATA / "started_ok"

RESTART_CHAT_FILE = DATA / "restart_chat"

ROLLBACK_FILE = DATA / "rolled_back"

SB_NAME = env("SANDBOX_CONTAINER", "kobold-agent-sandbox")

SB_IMAGE = env("SANDBOX_IMAGE", "kobold-agent-sandbox")

SB_NET = env("SANDBOX_NETWORK", "bridge")  # "none" = без интернета

SB_USER_NET = env("SANDBOX_USER_NETWORK", "none")  # сеть песочниц не-администраторов

SB_DISK_MB = setting("SANDBOX_DISK_MB", 2048)

SB_MAX_FILES = setting("SANDBOX_MAX_FILES", 20000)

MIN_FREE_MB = setting("MIN_FREE_DISK_MB", 1024)

SB_MEM = env("SANDBOX_MEMORY", "2g")

SB_CPUS = str(setting("SANDBOX_CPUS", 2.0))

SCHED_MAX = env_num("SCHEDULE_MAX_TASKS", 10, 0)      # задач на пользователя

SCHED_MIN_MINUTES = env_num("SCHEDULE_MIN_MINUTES", 5, 1)  # самый частый интервал

SB_IDLE = setting("SANDBOX_IDLE_MINUTES", 10.0)  # 0 = не закрывать песочницы после простоя

MCP_ADMIN_ONLY = env("MCP_ADMIN_ONLY", "1").lower() in ("1", "true", "yes")

MCP_ALLOW_HOST_STDIO = env("MCP_ALLOW_HOST_STDIO", "0").lower() in ("1", "true", "yes")

MCP_CONFIRM = env("MCP_CONFIRM", "1").lower() in ("1", "true", "yes")

MCP_ALLOW_PRIVATE = env("MCP_ALLOW_PRIVATE", "0").lower() in ("1", "true", "yes")

TAINT_CONFIRM = env("TAINT_CONFIRM", "1").lower() in ("1", "true", "yes")

LAYOUT = "7"  # пересоздать контейнеры после изменения защиты и прав /shared

USERS_DIR = WORKSPACE / "users"   # users/<id>: личная папка, в контейнере это /workspace

SHARED = WORKSPACE / "shared"     # общая папка пользователей и MCP-серверов, в контейнере /shared

MCP_HOME = DATA / "mcp_home"      # /workspace общего контейнера MCP; пользователям не виден

SHARED_SKILLS = SHARED / "skills"  # пишет только администратор, остальным только чтение

def user_dir(owner: int) -> Path:
    return USERS_DIR / str(owner)

IMG_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp"}

MAX_UPLOAD = 49 * 1024 * 1024

MAX_EXEC_BYTES = 200_000  # больше из одной команды в памяти не держим

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)

logging.getLogger("httpx").setLevel(logging.WARNING)

log = logging.getLogger("agent")

# Утилиты
def clip(s: str, n: int = TOOL_OUT_CHARS) -> str:
    """Обрезает длинный текст, оставляя начало и конец."""
    if len(s) <= n:
        return s
    head = int(n * 0.6)
    tail = n - head
    return f"{s[:head]}\n…[truncated {len(s) - n} chars]…\n{s[-tail:]}"

def strip_think(s: str) -> str:
    s = re.sub(r"<think>.*?</think>", "", s, flags=re.S)
    if "</think>" in s:  # открывающий тег мог быть в шаблоне
        s = s.split("</think>")[-1]
    if "<think>" in s:  # размышление оборвано по лимиту токенов
        s = s.split("<think>")[0]
    return s.strip()

def drop_reasoning(s: str) -> str:
    """Убирает размышления, чтобы вызовы инструментов из них не выполнялись.
    Теги внутри параметров инструмента (например, в тексте файла) не трогает."""
    while True:
        start, end, param = s.find("<think>"), s.find("</think>"), s.find("<parameter=")
        if start != -1 and (param == -1 or start < param):
            close = s.find("</think>", start)
            if close == -1:
                return s[:start]  # размышление оборвано
            s = s[:start] + s[close + len("</think>"):]
            continue
        # открывающий тег мог быть в шаблоне модели
        if end != -1 and s.rfind("<parameter=", 0, end) <= s.rfind("</parameter>", 0, end):
            s = s[end + len("</think>"):]
            continue
        return s

def est_text(s: str) -> int:
    return int(len(s) / 2.6) + 1

def est_msg(m: dict) -> int:
    n = 6
    c = m.get("content")
    if isinstance(c, str):
        n += est_text(c)
    if m.get("ctx"):
        n += est_text(m["ctx"])
    for tc in m.get("tool_calls") or []:
        n += est_text(json.dumps(tc, ensure_ascii=False))
    return n

def split_text(s: str, n: int = 4000) -> list[str]:
    s = s.strip() or "(пусто)"
    out = []
    while len(s) > n:
        cut = s.rfind("\n", 0, n)
        if cut < n // 2:
            cut = n
        out.append(s[:cut])
        s = s[cut:].lstrip("\n")
    out.append(s)
    return out

def dir_usage(root: Path) -> tuple[int, int]:
    """(байты, число файлов и папок); по симлинкам не ходим."""
    size = count = 0
    stack = [root]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for e in entries:
                    count += 1
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            size += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return size, count

def disk_problem(root: Path, incoming: int = 0) -> Optional[str]:
    """Причина не записывать в эту папку, либо None."""
    probe = root if root.exists() else BASE
    if shutil.disk_usage(probe).free - incoming < MIN_FREE_MB * 1024 * 1024:
        return f"на диске меньше {MIN_FREE_MB} МБ свободного места"
    size, count = dir_usage(root)
    if size + incoming > SB_DISK_MB * 1024 * 1024:
        return f"превышена квота папки {SB_DISK_MB} МБ: удалите ненужные файлы"
    if count >= SB_MAX_FILES:
        return f"в папке слишком много файлов (лимит {SB_MAX_FILES}): удалите ненужные"
    return None

def safe_path(p: str, owner: int) -> Path:
    """Resolve a file path inside the calling user's workspace or /shared."""
    return workspace_path(p, owner, USERS_DIR, SHARED)

def display_path(q: Path, owner: int) -> str:
    return workspace_display_path(q, owner, USERS_DIR, SHARED)

def migrate_layout() -> None:
    """Старая раскладка (всё в корне WORKSPACE) -> users/<главный админ> + shared."""
    user_root(USERS_DIR, PRIMARY_ADMIN)
    shared_root = safe_path("/shared", PRIMARY_ADMIN)
    shared_root.mkdir(parents=True, exist_ok=True)
    prepare_shared()
    legacy = [p for p in WORKSPACE.iterdir() if p.name not in ("users", "shared") and p != DATA]
    if not legacy:
        return
    dest = user_root(USERS_DIR, PRIMARY_ADMIN)
    old_local = WORKSPACE / ".local"
    if old_local.exists() and not (SHARED / ".local").exists():
        shutil.copytree(old_local, SHARED / ".local")  # установленные MCP-серверы должны остаться доступными
    for p in legacy:
        if not (dest / p.name).exists():
            shutil.move(str(p), str(dest / p.name))
    log.info("Файлы старой раскладки перенесены в %s", dest)

def prepare_shared() -> None:
    """Создаёт общие папки. При первом запуске переносит установленные MCP-пакеты в закрытую папку."""
    SHARED.mkdir(parents=True, exist_ok=True)
    if SHARED_SKILLS.is_symlink() or (SHARED_SKILLS.exists() and not SHARED_SKILLS.is_dir()):
        SHARED_SKILLS.unlink()
    SHARED_SKILLS.mkdir(exist_ok=True)
    if not MCP_HOME.exists():
        MCP_HOME.mkdir(parents=True)
        old = SHARED / ".local"
        if old.is_dir() and not old.is_symlink():
            shutil.copytree(old, MCP_HOME / ".local", symlinks=True)

def normalize(v: list[float]) -> array:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return array("f", [x / n for x in v])

def dot(a: array, b: array) -> float:
    return sum(x * y for x, y in zip(a, b))

def markdown_to_html(text: str) -> str:
    """Минимум разметки, который понимает Telegram: блоки кода, `код`, **жирный**, заголовки."""
    out = []
    for i, part in enumerate(re.split(r"```[\w+\-]*\n?", text)):
        if i % 2:
            out.append(f"<pre>{html.escape(part.rstrip(), quote=False)}</pre>")
            continue
        for j, piece in enumerate(re.split(r"`([^`\n]+)`", part)):
            piece = html.escape(piece, quote=False)
            if j % 2:
                out.append(f"<code>{piece}</code>")
                continue
            piece = re.sub(r"(?m)^#{1,6}[ \t]+(.+)$", lambda m: "<b>" + m.group(1).replace("**", "") + "</b>", piece)
            out.append(re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", piece))
    return "".join(out)

def split_reply(text: str) -> list[str]:
    """Делит длинный ответ так, чтобы блоки кода не разрывались без закрытия."""
    parts, opened = [], False
    for part in split_text(text, 3500):
        if opened:
            part = "```\n" + part
        opened = part.count("```") % 2 == 1
        parts.append(part + "\n```" if opened else part)
    return parts

async def send_reply(bot, chat_id: int, text: str) -> None:
    for part in split_reply(text):
        try:
            await bot.send_message(chat_id, markdown_to_html(part), parse_mode="HTML")
        except Exception:  # noqa: BLE001 — кривая разметка: отправляем как есть
            await bot.send_message(chat_id, part)
