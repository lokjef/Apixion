"""Команды и сообщения Telegram."""
from __future__ import annotations

import asyncio
import json
import re
import shlex
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from config import (
    ADMINS,
    ALLOWED,
    PRIMARY_ADMIN,
    CTX,
    IMG_EXT,
    OK_FILE,
    RAG_MIN_SCORE,
    RESTART_CHAT_FILE,
    ROLLBACK_FILE,
    SB_NAME,
    TOOL_MODE,
    VERSION,
    clip,
    disk_problem,
    display_path,
    est_msg,
    log,
    migrate_layout,
    safe_path,
    send_reply,
    split_text,
)
from core import Agent, ScheduledTaskCancelled, ScheduledTaskUncertainError, TurnCtx
from rag import DOC_EXT, docx_text
from scheduler import Secretary, compute_next


# Telegram
agent: Agent = None  # type: ignore  # задаётся в agent.main()

HELP = (
    "Я агент на вашей локальной модели (KoboldCpp).\n\n"
    "Пишите текст и присылайте файлы (изображения не поддерживаются). Могу искать в интернете, писать и запускать код в песочнице, "
    "присылать файлы, использовать MCP-серверы и долгую память.\n\n"
    "/reset — очистить историю диалога\n/auto on|off|status|forget — автоответчик apixion в ваших чатах (secretary mode)\n/undo — убрать из истории последний запрос и ответ\n/stop — остановить текущую задачу\n/status — контекст и сервисы\n"
    "/memory — что я помню, /memory del N — удалить, /memory clear — удалить всё, /memory pin N — всегда учитывать\n"
    "/docs — проиндексированные файлы, /docs del N — удалить\n"
    "/rag запрос — проверить, что находит поиск и с какими оценками\n"
    "/cron — ваши задачи по расписанию (создаются просьбой к агенту), /cron del N — удалить\n"
    "/env КЛЮЧ=ЗНАЧЕНИЕ — изменить настройку в .env и перезапустить (/env без аргументов — список)\n"
    "/restart — перезапустить бота\n"
    "Обновление кода: пришлите agent.py или .zip с подписью /update\n"
    "/mcp — список MCP-серверов\n"
    "/mcp_add <имя> http|sse <url>\n"
    "/mcp_add <имя> stdio <команда> [аргументы…]\n"
    "/mcp_add <имя> github <токен> — GitHub MCP (токен из сообщения удаляется)\n"
    "/mcp_add <имя> sandbox <команда> — MCP-сервер, установленный в песочнице\n"
    "/mcp_remove <имя>\n/sandbox_reset — закрыть вашу песочницу (файлы сохраняются)\n\n"
    "Только администратору: /mcp_add, /mcp_remove, /env, /restart, /update, /sandbox_reset mcp."
)

async def keep_typing(bot, chat_id: int) -> None:
    try:
        while True:
            await bot.send_chat_action(chat_id, "typing")
            await asyncio.sleep(4)
    except asyncio.CancelledError:
        pass
    except Exception:  # noqa: BLE001
        pass

TOOL_LABELS = {
    "web_search": "ищу в интернете", "sandbox_exec": "выполняю команду", "write_file": "пишу файл",
    "read_file": "читаю файл", "send_file": "отправляю файл", "list_skills": "смотрю навыки",
    "read_skill": "читаю навык", "create_skill": "создаю навык", "memory_save": "запоминаю",
    "memory_search": "вспоминаю", "memory_delete": "удаляю из памяти", "doc_search": "ищу в файлах", "index_file": "индексирую файл",
    "mcp_search": "ищу инструмент", "mcp_execute": "запускаю инструмент",
    "schedule_task": "ставлю задачу", "list_tasks": "смотрю задачи", "cancel_task": "отменяю задачу",
}

class Progress:
    """Одно служебное сообщение с ходом работы; после ответа удаляется."""

    def __init__(self, bot, chat_id: int) -> None:
        self.bot, self.chat_id = bot, chat_id
        self.message = None
        self.steps: list[str] = []
        self.shown = ""

    async def __call__(self, tool: str) -> None:
        if tool:
            self.steps.append(f"• {TOOL_LABELS.get(tool, tool)}")
        elif not self.steps:
            return  # на простой вопрос служебное сообщение не нужно
        text = "\n".join(self.steps[-6:] + ([] if tool else ["• думаю…"]))
        if text == self.shown:
            return
        self.shown = text
        try:
            if self.message is None:
                self.message = await self.bot.send_message(self.chat_id, text, disable_notification=True)
            else:
                await self.message.edit_text(text)
        except Exception:  # noqa: BLE001
            pass

    async def close(self) -> None:
        if self.message is not None:
            try:
                await self.message.delete()
            except Exception:  # noqa: BLE001
                pass

APPROVAL_TIMEOUT = 600

PENDING: dict[str, tuple[int, asyncio.Future]] = {}  # ключ кнопки -> (чей, ответ)

def deny_pending(chat_id: int) -> None:
    for owner, fut in list(PENDING.values()):
        if owner == chat_id and not fut.done():
            fut.set_result(False)

async def ask_approval(bot, chat_id: int, text: str) -> bool:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    key = uuid.uuid4().hex[:12]
    fut = asyncio.get_running_loop().create_future()
    PENDING[key] = (chat_id, fut)
    keys = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Разрешить", callback_data=f"ap:{key}:1"),
                                  InlineKeyboardButton("⛔ Отклонить", callback_data=f"ap:{key}:0")]])
    try:
        log.info("жду подтверждения пользователя в Telegram")
        await bot.send_message(chat_id, "⚠️ Нужно подтверждение\n" + text[:3900], reply_markup=keys)
        return await asyncio.wait_for(fut, APPROVAL_TIMEOUT)
    except asyncio.TimeoutError:
        return False
    finally:
        PENDING.pop(key, None)

async def on_approval(update, context) -> None:
    q = update.callback_query
    _, key, value = q.data.split(":")
    owner, fut = PENDING.get(key, (None, None))
    if fut is None or fut.done() or q.from_user.id != owner:
        await q.answer("Запрос уже неактуален.")
    else:
        fut.set_result(value == "1")
        await q.answer("Разрешено" if value == "1" else "Отклонено")
    try:
        await q.edit_message_reply_markup(None)
    except Exception:  # noqa: BLE001
        pass

async def handle(update, context, content: str, query: Optional[str] = None, tainted: bool = False) -> None:
    chat_id = update.effective_chat.id
    st = agent.state(chat_id)
    if st.lock.locked():
        await context.bot.send_message(chat_id, "⏳ Предыдущая задача ещё идёт, ваше сообщение в очереди. /stop — прервать.")
    async with st.lock:
        typing = asyncio.create_task(keep_typing(context.bot, chat_id))
        progress = Progress(context.bot, chat_id)
        try:
            tctx = TurnCtx(context.bot, chat_id, progress=progress, tainted=tainted,
                           index=lambda name, path, data: index_upload(chat_id, name, path, data),
                           approve=lambda text: ask_approval(context.bot, chat_id, text))
            answer = await agent.run_turn(st, tctx, content, query)
        except Exception as e:  # noqa: BLE001
            log.exception("turn failed")
            answer = f"❌ Ошибка: {e}"
        finally:
            typing.cancel()
            await progress.close()
    await send_reply(context.bot, chat_id, answer)

def save_inbox(name: str, data: bytes, owner: int) -> str:
    problem = disk_problem(safe_path("/workspace", owner), len(data))
    if problem:
        raise ValueError(problem)
    inbox = safe_path("/workspace/inbox", owner)
    inbox.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^\w.\-]+", "_", name)[:80] or "file"
    p = safe_path(f"/workspace/inbox/{int(time.time())}_{uuid.uuid4().hex[:8]}_{name}", owner)
    p.write_bytes(data)
    return display_path(p, owner)

async def on_text(update, context) -> None:
    await handle(update, context, update.message.text)

async def on_photo(update, context) -> None:
    await update.message.reply_text("Изображения не поддерживаются.")

async def on_document(update, context) -> None:
    msg = update.message
    doc = msg.document
    if (doc.mime_type or "").startswith("image/") or Path(doc.file_name or "").suffix.lower() in IMG_EXT:
        await msg.reply_text("Изображения не поддерживаются.")
        return
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        await msg.reply_text("Файл больше 20 МБ: Telegram не позволяет боту скачать такой.")
        return
    f = await doc.get_file()
    data = bytes(await f.download_as_bytearray())
    try:
        path = save_inbox(doc.file_name or "file", data, update.effective_chat.id)
    except ValueError as e:
        await msg.reply_text(f"Файл не сохранён: {e}")
        return
    note, preview = await index_upload(update.effective_chat.id, doc.file_name or "file", path, data)
    preview_text = f"\n[extracted text preview: {preview[:3000]}]" if preview else ""
    await handle(update, context,
                 f"{msg.caption or 'The user sent a file.'}\n[file saved: {path}, {len(data)} bytes{note}]{preview_text}",
                 msg.caption or "", tainted=bool(preview))

OCR_PAGES = 20

async def extract_text(owner: int, name: str, path: str, data: bytes) -> str:
    ext = Path(name).suffix.lower()
    if ext == ".docx":
        return docx_text(data)
    if ext == ".pdf":  # только текстовый слой; сканы не распознаются
        out_name = path + ".txt"
        result = await agent.sandbox.exec(
            f"pdftotext -layout {shlex.quote(path)} {shlex.quote(out_name)}", 120, owner)
        if not result.startswith("[exit 0]"):
            raise RuntimeError("не удалось прочитать PDF: " + result[:300])
        target = safe_path(out_name, owner)
        try:
            text = target.read_text("utf-8", errors="replace")[:2_000_000]
        finally:
            target.unlink(missing_ok=True)
        if text.strip():
            return text
        # скан без текстового слоя: распознаём первые страницы
        script = (f"d=$(mktemp -d) && pdftoppm -r 150 -l {OCR_PAGES} -png {shlex.quote(path)} $d/p && "
                  f"for f in $d/p*; do tesseract $f stdout -l rus+eng 2>/dev/null; done > {shlex.quote(out_name)}; "
                  f"rc=$?; rm -rf $d; exit $rc")
        result = await agent.sandbox.exec(script, 600, owner)
        if not result.startswith("[exit 0]") or not target.is_file():
            raise RuntimeError("не удалось распознать скан: " + result[:300])
        try:
            return target.read_text("utf-8", errors="replace")[:2_000_000]
        finally:
            target.unlink(missing_ok=True)
    if b"\x00" in data[:4000]:
        return ""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1251", "replace")

async def index_upload(owner: int, name: str, path: str, data: bytes) -> tuple[str, str]:
    """Extracts, indexes and returns (status note, short model preview)."""
    if Path(name).suffix.lower() not in DOC_EXT:
        return "", ""
    try:
        extracted = await extract_text(owner, name, path, data)
        count, truncated = await agent.rag.add_document(owner, name, extracted)
    except Exception as e:  # noqa: BLE001
        log.warning("не удалось проиндексировать %s: %s", name, e)
        return f"; not indexed: {e}", ""
    if not count:
        return "; no text found", ""
    note = f"; indexed for doc_search: {count} parts" + (" (only the beginning of the file)" if truncated else "")
    return note, extracted[:4000]

async def cmd_start(update, context) -> None:
    await update.message.reply_text(HELP)

async def cmd_reset(update, context) -> None:
    st = agent.state(update.effective_chat.id)
    deny_pending(update.effective_chat.id)
    await agent.stop(st)
    async with st.lock:
        agent.reset(update.effective_chat.id)
    await update.message.reply_text("История очищена.")

async def cmd_undo(update, context) -> None:
    chat_id = update.effective_chat.id
    st = agent.state(chat_id)
    if st.lock.locked():
        await update.message.reply_text("Сейчас идёт задача. Сначала /stop, потом /undo.")
        return
    async with st.lock:
        removed = agent.undo(chat_id)
    if removed is None:
        await update.message.reply_text("Убирать нечего: история пуста или уже свёрнута в сводку.")
        return
    await update.message.reply_text(
        "Убрал из истории последний запрос и ответ на него:\n«" + clip(removed, 200) + "»\n"
        "Изменения в файлах, память и задачи не отменяются.")

async def cmd_stop(update, context) -> None:
    chat_id = update.effective_chat.id
    deny_pending(chat_id)
    await agent.stop(agent.state(chat_id))
    await update.message.reply_text("Останавливаю…")

async def cmd_status(update, context) -> None:
    st = agent.state(update.effective_chat.id)
    used = sum(est_msg(m) for m in st.history)
    budget = agent.budget(st)
    rc, out = await agent.sandbox._docker("inspect", "-f", "{{.State.Status}}", agent.sandbox.name(update.effective_chat.id))
    await update.message.reply_text(
        f"История (оценка): ~{used} из {budget} доступных токенов (весь контекст {CTX})\nСообщений в истории: {len(st.history)}"
        f"{' (есть сводка)' if st.summary else ''}\nРежим инструментов: {TOOL_MODE}\nВерсия кода: {VERSION}\nПамять: {len(agent.rag.memories(update.effective_chat.id))} записей, файлов: {len(agent.rag.documents(update.effective_chat.id))}\nРоль: {'администратор' if update.effective_chat.id in ADMINS else 'пользователь'}\n"
        f"Песочница: {out.strip() if rc == 0 else 'закрыта (запустится при первой команде)'}\n\nMCP:\n{agent.hub.describe()}")

async def cmd_memory(update, context) -> None:
    uid, a = update.effective_chat.id, context.args or []
    if len(a) == 2 and a[0] == "del" and a[1].isdigit():
        ok = agent.rag.delete_memory(uid, int(a[1]))
        await update.message.reply_text("Удалено." if ok else "Нет такой записи.")
        return
    if a[:1] == ["clear"]:
        if a[1:] != ["yes"]:
            await update.message.reply_text("Удалить всю память? Отправьте: /memory clear yes")
            return
        for rid, _ in agent.rag.memories(uid):
            agent.rag.delete_memory(uid, rid)
        await update.message.reply_text("Память очищена.")
        return
    if len(a) == 2 and a[0] in ("pin", "unpin") and a[1].isdigit():
        ok = agent.rag.set_pinned(uid, int(a[1]), a[0] == "pin")
        await update.message.reply_text("Готово." if ok else "Нет такой записи.")
        return
    pinned = {rid for rid, _ in agent.rag.pinned(uid)}
    rows = agent.rag.memories(uid)
    text = "\n".join(f"{'📌 ' if i in pinned else ''}#{i} {t}" for i, t in rows) or "Память пуста."
    for part in split_text(text):
        await update.message.reply_text(part)

async def cmd_docs(update, context) -> None:
    uid, a = update.effective_chat.id, context.args or []
    if len(a) == 2 and a[0] == "del" and a[1].isdigit():
        ok = agent.rag.delete_document(uid, int(a[1]))
        await update.message.reply_text("Удалён из индекса." if ok else "Нет такого файла.")
        return
    rows = agent.rag.documents(uid)
    text = "\n".join(f"#{i} {n} — {c} кусков" for i, n, c in rows) or "Файлов в индексе нет. Пришлите документ."
    for part in split_text(text):
        await update.message.reply_text(part)

async def cmd_rag(update, context) -> None:
    """Диагностика поиска: что нашлось и с какими оценками."""
    uid, query = update.effective_chat.id, " ".join(context.args or [])
    if not query:
        await update.message.reply_text(f"/rag запрос. Сейчас порог RAG_MIN_SCORE={RAG_MIN_SCORE}.")
        return

    def rows(hits):
        return "\n".join(
            f"{'✅' if agent.rag.relevant(h) else '▫️'} {h.score:.2f} (смысл "
            f"{'нет' if h.cos is None else format(h.cos, '.2f')}, слова {h.kw:.2f}) "
            f"{h.source + ': ' if h.source else ''}{' '.join(h.text.split())[:120]}" for h in hits[:6]) or "пусто"

    text = (f"Порог {RAG_MIN_SCORE}. ✅ = будет подмешано.\n\nПамять:\n{rows(await agent.rag.search_memory(uid, query))}"
            f"\n\nФайлы:\n{rows(await agent.rag.search_documents(uid, query))}")
    for part in split_text(text):
        await update.message.reply_text(part)

async def cmd_mcp(update, context) -> None:
    await update.message.reply_text(agent.hub.describe())

GITHUB_MCP_URL = "https://api.githubcopilot.com/mcp/"

MCP_ADD_USAGE = (
    "Формат:\n/mcp_add имя github <токен>\n"
    "/mcp_add имя http <url> [--bearer ТОКЕН] [--header Имя=Значение]\n"
    "/mcp_add имя sse <url> [--bearer ТОКЕН] [--header Имя=Значение]\n"
    "/mcp_add имя stdio <команда> [аргументы…] — хостовый запуск, только с MCP_ALLOW_HOST_STDIO=1\n"
    "/mcp_add имя sandbox <команда> [аргументы…] — рекомендуемый запуск в Docker"
)

def parse_mcp_add(a: list[str]) -> Optional[tuple[str, dict]]:
    """Разбор /mcp_add. Возвращает (имя, конфиг) или None, если формат неверный."""
    if len(a) < 3:
        return None
    name, kind, rest = a[0], a[1], a[2:]
    if kind == "github":  # официальный удалённый GitHub MCP, авторизация по PAT
        if len(rest) != 1 or not rest[0].strip():
            return None
        return name, {"url": GITHUB_MCP_URL, "type": "http",
                      "headers": {"Authorization": f"Bearer {rest[0]}"}}
    if kind not in ("http", "sse", "stdio", "sandbox"):
        return None
    headers: dict[str, str] = {}
    envs: dict[str, str] = {}
    plain: list[str] = []
    i = 0
    while i < len(rest):
        t = rest[i]
        if t == "--bearer" and i + 1 < len(rest):
            headers["Authorization"] = f"Bearer {rest[i + 1]}"
            i += 2
        elif t in ("--header", "--env") and i + 1 < len(rest) and "=" in rest[i + 1]:
            k, v = rest[i + 1].split("=", 1)
            (headers if t == "--header" else envs)[k] = v
            i += 2
        else:
            plain.append(t)
            i += 1
    if not plain:
        return None
    if kind == "sandbox":  # запуск внутри контейнера песочницы: docker exec -i
        args = ["exec", "-i", "-w", "/workspace"]
        for k, v in envs.items():
            args += ["-e", f"{k}={v}"]
        return name, {"command": "docker", "args": args + [SB_NAME] + plain}
    if kind == "stdio":
        cfg: dict[str, Any] = {"command": plain[0], "args": plain[1:]}
        if envs:
            cfg["env"] = envs
    else:
        cfg = {"url": plain[0], "type": kind}
        if headers:
            cfg["headers"] = headers
    return name, cfg

async def cmd_mcp_add(update, context) -> None:
    parsed = parse_mcp_add(context.args or [])
    if not parsed:
        await update.message.reply_text(MCP_ADD_USAGE)
        return
    name, cfg = parsed
    chat_id = update.effective_chat.id
    deleted = False
    if "headers" in cfg or "env" in cfg:  # в сообщении токен: убираем его из чата
        try:
            await update.message.delete()
            deleted = True
        except Exception:  # noqa: BLE001
            pass
    await context.bot.send_message(chat_id, "Подключаю…")
    if cfg.get("command") == "docker" and SB_NAME in cfg.get("args", []):
        try:
            await agent.sandbox.ensure_container()  # песочница должна работать
        except Exception as e:  # noqa: BLE001
            await context.bot.send_message(chat_id, f"Песочница недоступна: {e}")
            return
    result = await agent.hub.add(name, cfg)
    note = ("\nСообщение с токеном удалено из чата." if deleted else
            "\n⚠️ Не удалось удалить сообщение с токеном, удалите его вручную."
            if ("headers" in cfg or "env" in cfg) else "")
    await context.bot.send_message(chat_id, result + note)

async def cmd_mcp_remove(update, context) -> None:
    if not context.args:
        await update.message.reply_text("/mcp_remove <имя>")
        return
    await update.message.reply_text(await agent.hub.remove(context.args[0]))

async def cmd_sandbox_reset(update, context) -> None:
    uid = update.effective_chat.id
    if (context.args or [""])[0].lower() == "mcp":
        if uid not in ADMINS:
            await update.message.reply_text("Только для администратора.")
            return
        await agent.sandbox.reset(None)
        await update.message.reply_text("Общая песочница MCP удалена. Подключённые в ней MCP-серверы отключились: /restart.")
        return
    await update.message.reply_text(await agent.sandbox.reset(uid))

async def deny(update, context) -> None:
    await update.message.reply_text("Эта команда только для администратора.")

SCHED = {"task": None}

BG_TASKS: set = set()

async def _run_scheduled_claim(bot, claimed: tuple) -> None:
    mode, tid, owner, kind, spec, prompt, next_run, status, attempts, result, delivery_attempts = claimed
    if mode == "run":
        if not agent.store.task_status(tid, owner):
            return  # удалена до запуска
        try:
            answer = await agent.run_scheduled(bot, tid, owner, prompt)
            if not agent.store.save_task_result(tid, f"⏰ Задача #{tid}\n\n{answer}"):
                log.error("не удалось сохранить результат задачи %s", tid)
                return
        except ScheduledTaskCancelled:
            log.info("задача %s отменена во время выполнения", tid)
            return
        except Exception as e:  # noqa: BLE001
            log.exception("scheduled task %s failed (attempt %s)", tid, attempts)
            limit = attempts if isinstance(e, ScheduledTaskUncertainError) else 3
            state = agent.store.retry_task(tid, f"{type(e).__name__}: {e}", time.time(), max_attempts=limit)
            if state in ("failed", "skipped"):
                try:
                    reason = ("ошибка после запуска инструмента, повтор отключён, чтобы не повторить действия"
                              if isinstance(e, ScheduledTaskUncertainError) else "3 неудачные попытки")
                    tail = " Следующий запуск будет по расписанию." if state == "skipped" else ""
                    await send_reply(bot, owner, f"❌ Задача #{tid} не выполнена: {reason}.{tail}")
                except Exception:
                    log.exception("не удалось отправить уведомление об ошибке задачи %s", tid)
            return
        # Reload result into a delivery claim. No model/tool execution occurs in this phase.
        claimed = agent.store.claim_task(tid, time.time())
        if not claimed or claimed[0] != "deliver":
            return
        mode, tid, owner, kind, spec, prompt, next_run, status, attempts, result, delivery_attempts = claimed

    if not agent.store.task_status(tid, owner):
        return  # удалена до отправки
    try:
        await send_reply(bot, owner, result or f"⏰ Задача #{tid}: результат отсутствует.")
    except Exception as e:  # noqa: BLE001
        state = agent.store.retry_delivery(tid, f"{type(e).__name__}: {e}", time.time(), max_attempts=3)
        log.warning("delivery of scheduled task %s failed (%s): %s", tid, state, e)
        return
    agent.store.complete_task(tid, time.time())
    if result:
        await agent.record_delivery(owner, tid, result)


async def dispatch_due(bot, now: Optional[float] = None) -> list[int]:
    """Claims due jobs atomically. Model runs max 3 times; delivery retries never rerun tools."""
    now = time.time() if now is None else float(now)
    started = []
    for tid, owner, kind, spec, prompt, next_run, status, retry_at in agent.store.due_tasks(now):
        if owner not in ALLOWED:
            agent.store.delete_task(tid)
            continue
        recurring_due = status == "pending" and kind != "once" and retry_at is None
        # Missed recurring runs are skipped without executing a backlog.
        # Advance their schedule directly because they are intentionally not claimed.
        if recurring_due and now - next_run > 600:
            try:
                agent.store.set_next(tid, compute_next(kind, spec, now), now)
            except Exception:
                log.exception("не удалось пересчитать задачу %s; задача отключена", tid)
                agent.store.disable_task(tid, "Invalid schedule")
            continue

        # Claim against the original due timestamp BEFORE advancing next_run.
        # Otherwise the due predicate becomes false and the recurring task is
        # silently skipped (especially visible in Windows candidate tests).
        claimed = agent.store.claim_task(tid, now)
        if not claimed:
            continue
        if recurring_due:
            try:
                agent.store.set_next(tid, compute_next(kind, spec, now), now)
            except Exception:
                log.exception("не удалось пересчитать задачу %s; задача отключена", tid)
                agent.store.disable_task(tid, "Invalid schedule")
                continue
        started.append(tid)
        task = asyncio.create_task(_run_scheduled_claim(bot, claimed))
        BG_TASKS.add(task)
        task.add_done_callback(BG_TASKS.discard)
    return started

async def scheduler_loop(bot) -> None:
    try:
        while True:
            await asyncio.sleep(30)
            try:
                await dispatch_due(bot)
            except Exception:  # noqa: BLE001
                log.exception("ошибка планировщика")
    except asyncio.CancelledError:
        pass

async def cmd_cron(update, context) -> None:
    chat_id = update.effective_chat.id
    a = context.args or []
    if len(a) == 2 and a[0] == "del" and a[1].isdigit():
        ok = await agent.cancel_task(int(a[1]), chat_id)
        await update.message.reply_text("Задача удалена." if ok else "Нет такой задачи.")
        return
    rows = agent.store.list_tasks(chat_id)
    if not rows:
        await update.message.reply_text("Задач по расписанию нет. Попросите агента, например: «каждый день в 9:00 присылай сводку новостей».")
        return
    lines = []
    for i, k, sp, pr, nx in rows:
        state = agent.store.task_status(i, chat_id) or ("unknown", 0, 0, "")
        status, attempts, delivery_attempts, error = state
        extra = f"\n   состояние: {status}; попытки: {attempts}; доставка: {delivery_attempts}"
        if error:
            extra += f"\n   последняя ошибка: {clip(error, 180)}"
        lines.append(f"#{i} {sp if k == 'cron' else k + ' ' + sp}\n   след. запуск {datetime.fromtimestamp(nx):%d.%m %H:%M}\n   {clip(pr, 120)}{extra}")
    await update.message.reply_text("\n".join(lines) + "\n\nУдалить: /cron del НОМЕР")

async def update_image(bot) -> None:
    """В фоне: собирает или пересобирает образ. Без Docker бот работает, только без песочницы."""
    try:
        state = await agent.sandbox.image_state()
        if state == "current":
            return
        rc, _ = await agent.sandbox._docker("version")
        if rc != 0:
            await bot.send_message(PRIMARY_ADMIN, "⚠️ Docker не отвечает: команды и чтение PDF пока не работают.")
            return
        await bot.send_message(PRIMARY_ADMIN, "🔧 Собираю образ песочницы, это может занять несколько минут.")
        await agent.sandbox.ensure_image(rebuild=True)
        await bot.send_message(PRIMARY_ADMIN, "✅ Образ песочницы готов.")
    except Exception as e:  # noqa: BLE001
        log.exception("обновление образа не удалось")
        try:
            await bot.send_message(PRIMARY_ADMIN, "❌ " + str(e)[:1500])
        except Exception:  # noqa: BLE001
            pass


SECRETARY: dict = {}  # "it" -> Secretary, "task" -> очередь ответов

def secretary() -> Secretary:
    if "it" not in SECRETARY:
        SECRETARY["it"] = Secretary(agent.store, agent.kobold)
    return SECRETARY["it"]

async def on_business_message(update, context) -> None:
    await secretary().on_message(context.bot, update.business_message)

async def on_business_connection(update, context) -> None:
    c = update.business_connection
    secretary().connections[c.id] = (time.time(), c)
    log.info("secretary mode: подключение %s", "включено" if c.is_enabled else "отключено")

async def cmd_auto(update, context) -> None:
    uid, arg = update.effective_chat.id, (context.args or ["status"])[0].lower()
    s = secretary()
    if arg in ("on", "off"):
        s.set_enabled(uid, arg == "on")
    elif arg == "forget":
        s.forget(uid)
    elif arg != "status":
        await update.message.reply_text("/auto on | off | status | forget")
        return
    await update.message.reply_text(s.status(uid, time.time()))

async def post_init(app) -> None:
    # Defer the watchdog success marker and user notification until critical startup work ends.
    note = ""
    restart_chat: Optional[int] = None
    if ROLLBACK_FILE.exists():
        note = "⚠️ Новая версия не запустилась, восстановлена прежняя."
    elif RESTART_CHAT_FILE.exists():
        note = f"✅ Бот перезапущен. Версия кода: {VERSION}"
    if RESTART_CHAT_FILE.exists():
        try:
            restart_chat = int(RESTART_CHAT_FILE.read_text().strip())
        except (OSError, ValueError) as e:
            log.warning("не удалось прочитать адрес для сообщения о перезапуске: %s", e)

    migrate_layout()
    interrupted = agent.store.recover_interrupted_tasks()
    await agent.sandbox.cleanup()  # хвосты песочниц пользователей от прошлого запуска
    agent.sandbox.start_reaper()
    SCHED["task"] = asyncio.create_task(scheduler_loop(app.bot))
    SECRETARY["task"] = asyncio.create_task(secretary().run(app.bot))
    agent.hub.load()
    if any(SB_NAME in json.dumps(c) for c in agent.hub.cfg.values()):
        try:  # MCP-серверы в песочнице стартуют через docker exec, контейнер должен уже работать
            await agent.sandbox.ensure_container(None)
        except Exception as e:  # noqa: BLE001
            log.warning("Песочница MCP не запущена, MCP-серверы в ней не подключатся: %s", e)
    await agent.hub.start_all()
    log.info("MCP:\n%s", agent.hub.describe())

    OK_FILE.parent.mkdir(parents=True, exist_ok=True)
    OK_FILE.write_text(str(time.time()))  # watchdog sees success only after critical init completes
    for tid, owner, kind in interrupted:
        tail = "выполнится снова по расписанию" if kind != "once" else "повторно не запускаю, чтобы не повторить действия"
        try:
            await app.bot.send_message(owner, f"⚠️ Задача #{tid} прервана перезапуском: {tail}.")
        except Exception:  # noqa: BLE001
            log.warning("не удалось сообщить о прерванной задаче %s", tid)
    task = asyncio.create_task(update_image(app.bot))
    BG_TASKS.add(task)
    task.add_done_callback(BG_TASKS.discard)
    if restart_chat is not None:
        RESTART_CHAT_FILE.unlink(missing_ok=True)
        if note:
            try:
                await app.bot.send_message(restart_chat, note)
            except Exception as e:  # noqa: BLE001
                log.warning("не удалось сообщить о перезапуске: %s", e)
    if ROLLBACK_FILE.exists():
        ROLLBACK_FILE.unlink(missing_ok=True)

async def post_shutdown(app) -> None:
    if SCHED["task"]:
        SCHED["task"].cancel()
    await agent.hub.stop_all()
    if SECRETARY.get("task"):
        SECRETARY["task"].cancel()
    await agent.sandbox.shutdown()  # закрываем все песочницы; файлы остаются в папках
    await agent.kobold.http.aclose()
    agent.store.db.close()
