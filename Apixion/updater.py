"""/update, /env, /restart и откат."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Optional

from config import (
    BASE,
    DATA,
    NUMERIC,
    OK_FILE,
    RESTART_CHAT_FILE,
    SB_IMAGE,
    clip,
)


# Удалённое обновление из Telegram: /update (файл), /env, /restart
UPDATABLE = {"agent.py", "config.py", "kobold.py", "sandbox.py", "mcp_hub.py", "rag.py", "toolspec.py", "core.py",
             "telegram_ui.py", "updater.py", "scheduler.py", "skills_lib.py", "security.py", "mcp_config.py", "storage.py",
             "Dockerfile.sandbox", "requirements.txt", "requirements.lock", "README.md", ".env.example", ".gitignore"}

UPDATABLE_DIRS = re.compile(r"^(tests/[A-Za-z0-9_]+\.py|skills/[a-z0-9-]+/(SKILL\.md|references/[A-Za-z0-9_-]+\.(md|txt|json|yaml|yml|csv)))$")

ENV_KEYS = set(NUMERIC) | {"TOOL_MODE", "KOBOLD_URL", "SANDBOX_NETWORK", "SANDBOX_MEMORY", "MCP_ADMIN_ONLY",
                           "MCP_ALLOW_HOST_STDIO", "MCP_ALLOW_PRIVATE", "MCP_CONFIRM", "TAINT_CONFIRM",
                           "SANDBOX_USER_NETWORK", "RAG_AUTO", "EMBED_QUERY_PREFIX", "EMBED_DOC_PREFIX"}

# токен бота и список пользователей отсюда менять нельзя
RESTART = {"requested": False}

WATCHDOG_DELAY = 600  # на случай зависания; упавший процесс сторож замечает сразу

MANIFEST = DATA / "update_manifest.json"

BACKUP = BASE / ".backup"

INSTALLING = BASE / ".installing"  # есть, пока файлы заменяются; восстановление делает agent.py

# Сторож: отдельный процесс. Если новая версия не отметилась в started_ok, гасит её и возвращает прежние файлы.
WATCHDOG = r"""
import json, os, shutil, signal, subprocess, sys, time
base, ok, t0, delay, script, manifest, pid = sys.argv[1:8]
end = time.time() + float(delay)
def started():
    return os.path.exists(ok) and os.path.getmtime(ok) >= float(t0)
def alive(p):
    if os.name == "nt":  # os.kill(pid, 0) на Windows завершил бы процесс
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, p)
        if not h:
            return False
        code = ctypes.c_ulong()
        k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return code.value == 259
    try:
        os.kill(p, 0)
    except OSError:
        return False
    try:
        with open("/proc/%d/stat" % p) as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True
while time.time() < end and not started() and alive(int(pid)):
    time.sleep(1)
if not started() and os.path.exists(manifest):
    if alive(int(pid)):
        try:
            os.kill(int(pid), signal.SIGTERM)
            time.sleep(3)
        except OSError:
            pass
    with open(manifest, encoding="utf-8") as f:
        files = json.load(f)
    for rel, backup in files.items():
        target = os.path.join(base, rel)
        if backup:
            shutil.copyfile(os.path.join(base, backup), target)
        elif os.path.exists(target):
            os.remove(target)
    os.remove(manifest)
    open(os.path.join(os.path.dirname(ok), "rolled_back"), "w").write("1")
    subprocess.Popen([sys.executable, script], cwd=base)
"""

def bad_env_value(key: str, value: str) -> Optional[str]:
    """Проверка до записи в .env. None = значение подходит."""
    if len(value) > 200 or any(c in value for c in "#\r\n"):
        return "недопустимые символы или слишком длинно"
    if key in NUMERIC:
        kind, lo, hi = NUMERIC[key]
        try:
            number = kind(value)
        except ValueError:
            return "нужно число" if kind is float else "нужно целое число"
        if not lo <= number <= hi:
            return f"допустимо от {lo} до {hi}"
    if key in ("MCP_ADMIN_ONLY", "MCP_ALLOW_HOST_STDIO", "RAG_AUTO") and value not in ("0", "1"):
        return "0 или 1"
    if key == "TOOL_MODE" and value not in ("native", "text"):
        return "native или text"
    if key == "KOBOLD_URL" and not re.fullmatch(r"https?://[^\s/]+(:\d+)?(/\S*)?", value):
        return "нужен адрес http://..."
    if key == "SANDBOX_MEMORY" and not re.fullmatch(r"\d+[bkmg]?", value, re.I):
        return "например 2g или 512m"
    if key in ("MCP_ALLOW_PRIVATE", "MCP_CONFIRM", "TAINT_CONFIRM") and value not in ("0", "1"):
        return "0 или 1"
    if key in ("SANDBOX_NETWORK", "SANDBOX_USER_NETWORK") and value not in ("bridge", "none"):
        return "bridge или none"
    return None

def read_update(name: str, data: bytes) -> dict[str, bytes]:
    """Один файл или zip -> {относительный путь: содержимое}. Секреты и чужие пути отклоняются."""
    if not name.lower().endswith(".zip"):
        if name not in UPDATABLE:
            raise ValueError("можно обновлять: .zip или " + ", ".join(sorted(UPDATABLE)))
        return {name: data}
    files: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        if len(infos) > 100 or sum(i.file_size for i in infos) > 5 * 1024 * 1024:
            raise ValueError("архив слишком большой")
        names = [i.filename for i in infos]
        prefix = names[0].split("/", 1)[0] if names else ""
        # zip целой папки: убираем общий верхний каталог
        if not (prefix not in ("", ".", "..", "tests", "skills", "data")
                and all(n.startswith(prefix + "/") for n in names)
                and any(n[len(prefix) + 1:] in UPDATABLE for n in names)):
            prefix = ""
        for info in infos:
            rel = info.filename[len(prefix) + 1:] if prefix else info.filename
            # локальные и служебные файлы молча пропускаем, не устанавливая
            if "__pycache__" in rel or rel.endswith(".bak") or rel == "mcp_servers.json":
                continue
            if rel not in UPDATABLE and not UPDATABLE_DIRS.fullmatch(rel):
                raise ValueError(f"в архиве недопустимый файл: {rel}")
            files[rel] = z.read(info)
    if not files:
        raise ValueError("архив пуст")
    return files

async def _run_process(*args: str, timeout: float = 900, cwd: Optional[str] = None,
                       env: Optional[dict] = None) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=cwd, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except FileNotFoundError as e:
        return 127, str(e)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, f"timeout after {timeout}s"
    return proc.returncode or 0, out.decode("utf-8", "replace")[-5000:]

def image_changed(files: dict[str, bytes]) -> bool:
    new = files.get("Dockerfile.sandbox")
    if new is None:
        return False
    current = BASE / "Dockerfile.sandbox"
    return not current.is_file() or current.read_bytes().replace(b"\r\n", b"\n") != new.replace(b"\r\n", b"\n")

async def validate_docker_candidate(stage: Path) -> Optional[str]:
    """Собирает новый образ под временным именем и проверяет его с теми же ограничениями, что в работе."""
    rc, out = await _run_process("docker", "version", timeout=30)
    if rc != 0:
        return "Это обновление меняет образ песочницы, поэтому нужен запущенный Docker. Запустите его и повторите."
    dockerfile = stage / "Dockerfile.sandbox"
    digest = hashlib.sha256(dockerfile.read_bytes()).hexdigest()
    candidate = f"{SB_IMAGE}:update-check-{digest[:12]}"
    rc, out = await _run_process(
        "docker", "build", "--label", f"kobold.dockerfile.sha256={digest}",
        "-t", candidate, "-f", str(dockerfile), str(stage), timeout=1800)
    if rc != 0:
        return "Образ не собрался:\n" + out
    name = f"teleg-update-smoke-{os.getpid()}-{int(time.time())}"
    try:
        args = ["docker", "run", "-d", "--init", "--name", name, "--network", "none", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--read-only", "--tmpfs", "/tmp:rw,size=512m"]
        if hasattr(os, "getuid"):
            args += ["--user", f"{os.getuid()}:{os.getgid()}"]
        rc, out = await _run_process(*args, candidate, timeout=60)
        if rc != 0:
            return "Контейнер не запустился:\n" + out
        await asyncio.sleep(2)
        rc, state = await _run_process("docker", "inspect", "-f", "{{.State.Running}}", name, timeout=20)
        if rc != 0 or state.strip() != "true":
            return 'Контейнер сразу завершился: проверьте CMD ["sleep", "infinity"].'
        smoke = ("python -c 'import numpy, pandas, matplotlib' && command -v bash sleep timeout zip unzip pdftotext")
        rc, out = await _run_process("docker", "exec", name, "bash", "-c", smoke, timeout=120)
        if rc != 0:
            return "В образе не хватает программ или пакетов:\n" + out
        rc, out = await _run_process("docker", "tag", candidate, SB_IMAGE, timeout=30)
        return None if rc == 0 else "Не удалось назначить проверенный образ:\n" + out
    finally:
        await _run_process("docker", "rm", "-f", name, timeout=30)
        await _run_process("docker", "image", "rm", candidate, timeout=60)

async def validate_update(files: dict[str, bytes]) -> Optional[str]:
    """Синтаксис, импорт и тесты; если меняется Dockerfile, ещё сборка и проверка образа."""
    for rel, data in files.items():
        if rel.endswith(".py"):
            try:
                compile(data, rel, "exec")
            except (SyntaxError, ValueError) as e:
                return f"{rel}: {e}"
    # тесты не должны видеть настройки и данные работающего бота
    hidden = set(read_env_file())
    example = BASE / ".env.example"
    if example.is_file():
        hidden |= set(re.findall(r"(?m)^([A-Z][A-Z0-9_]*)=", example.read_text("utf-8")))
    hidden |= {"WORKSPACE", "DATA_DIR", "MCP_CONFIG", "SANDBOX_CONTAINER", "SANDBOX_IMAGE"}
    clean_env = {k: v for k, v in os.environ.items() if k not in hidden}
    clean_env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONPATH="")
    with tempfile.TemporaryDirectory(dir=BASE, prefix="_candidate_") as tmp:
        stage = Path(tmp)
        for source in BASE.glob("*.py"):
            shutil.copyfile(source, stage / source.name)
        for folder in ("tests", "skills"):
            source_dir = BASE / folder
            if source_dir.is_dir():
                shutil.copytree(source_dir, stage / folder, dirs_exist_ok=True)
        if (BASE / "Dockerfile.sandbox").is_file():
            shutil.copyfile(BASE / "Dockerfile.sandbox", stage / "Dockerfile.sandbox")
        (stage / ".env").write_text("", "utf-8")  # иначе load_dotenv найдёт настоящий .env выше
        for rel, data in files.items():
            (stage / rel).parent.mkdir(parents=True, exist_ok=True)
            (stage / rel).write_bytes(data)
        if any(rel.endswith(".py") for rel in files):
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-c", "import agent; assert callable(agent.main)", cwd=tmp,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                env=clean_env,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), 60)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return "проверка импорта не уложилась в 60 секунд"
            if proc.returncode != 0:
                return out.decode("utf-8", "replace")[-2000:]
            if (stage / "tests").is_dir():
                rc, out_text = await _run_process(
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v", cwd=tmp, timeout=180,
                    env=clean_env)
                if rc != 0:
                    return "Python unit tests не пройдены:\n" + out_text
        docker_error = await validate_docker_candidate(stage) if image_changed(files) else None
        if docker_error:
            return docker_error
    return None

def install_files(files: dict[str, bytes]) -> None:
    """Всё или ничего: сначала готовит .new и копии, потом переключает; при сбое возвращает прежнее."""
    shutil.rmtree(BACKUP, ignore_errors=True)
    manifest: dict[str, Optional[str]] = {}
    staged: list[tuple[Path, Path]] = []
    try:
        for rel, data in files.items():
            target = BASE / rel
            manifest[rel] = None
            if target.exists():
                copy = BACKUP / rel
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(target, copy)
                manifest[rel] = f".backup/{rel}"
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".new")
            staged.append((tmp, target))
            tmp.write_bytes(data)
        MANIFEST.parent.mkdir(parents=True, exist_ok=True)
        MANIFEST.write_text(json.dumps(manifest), "utf-8")
        INSTALLING.write_text(json.dumps(manifest), "utf-8")
        try:
            for tmp, target in staged:
                os.replace(tmp, target)
        except Exception:
            for rel, backup in manifest.items():
                if backup:
                    shutil.copyfile(BASE / backup, BASE / rel)
                else:
                    (BASE / rel).unlink(missing_ok=True)
            MANIFEST.unlink(missing_ok=True)
            INSTALLING.unlink(missing_ok=True)
            raise
        INSTALLING.unlink(missing_ok=True)
    finally:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)

def read_env_file() -> dict[str, str]:
    out: dict[str, str] = {}
    p = BASE / ".env"
    if p.exists():
        for ln in p.read_text("utf-8").splitlines():
            m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", ln)
            if m:
                out[m.group(1)] = m.group(2)
    return out

def set_env_value(key: str, value: str) -> None:
    p = BASE / ".env"
    lines = p.read_text("utf-8").splitlines() if p.exists() else []
    out, done = [], False
    for ln in lines:
        if re.match(rf"^\s*{re.escape(key)}\s*=", ln):
            if not done:
                out.append(f"{key}={value}")
                done = True
        else:
            out.append(ln)
    if not done:
        out.append(f"{key}={value}")
    p.write_text("\n".join(out) + "\n", "utf-8")

def respawn(script: Optional[Path] = None, delay: float = WATCHDOG_DELAY) -> None:
    """Запускает бота заново плюс сторожа отката. Вызывается, когда polling уже остановлен."""
    script = script or BASE / "agent.py"
    OK_FILE.unlink(missing_ok=True)
    started = time.time()
    child = subprocess.Popen([sys.executable, str(script)], cwd=BASE)
    quiet = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.name == "nt":
        detach: dict[str, Any] = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        detach = {"start_new_session": True}
    subprocess.Popen([sys.executable, "-c", WATCHDOG, str(BASE), str(OK_FILE), str(started), str(delay),
                      str(script), str(MANIFEST), str(child.pid)], cwd=BASE, **quiet, **detach)

async def request_restart(update, context, text: str) -> None:
    chat_id = update.effective_chat.id
    RESTART_CHAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    RESTART_CHAT_FILE.write_text(str(chat_id))
    await context.bot.send_message(chat_id, text)
    RESTART["requested"] = True
    context.application.stop_running()

async def on_update_file(update, context) -> None:
    """Файл или zip с подписью /update: проверяет, заменяет и перезапускает бота."""
    msg = update.message
    doc = msg.document
    name = re.sub(r" ?\(\d+\)(?=\.[^.]+$)", "", Path(doc.file_name or "").name)  # "agent (1).py" -> "agent.py"
    if doc.file_size and doc.file_size > 5 * 1024 * 1024:
        await msg.reply_text("Файл больше 5 МБ.")
        return
    data = bytes(await (await doc.get_file()).download_as_bytearray())
    try:
        files = read_update(name, data)
    except (ValueError, zipfile.BadZipFile) as e:
        await msg.reply_text(f"❌ Обновление отклонено: {e}")
        return
    await msg.reply_text("Проверяю обновление. Если меняется образ песочницы, это займёт несколько минут…")
    err = await validate_update(files)
    if err:
        await msg.reply_text("❌ Обновление отклонено, прежний код остаётся.\n\n" + clip(err, 1500))
        return
    try:
        install_files(files)
    except OSError as e:
        await msg.reply_text(f"❌ Не удалось записать файлы, прежний код остаётся: {e}")
        return
    note = " Зависимости нужно установить на ПК (pip install -r requirements.txt)." if "requirements.txt" in files else ""
    if not any(rel.endswith(".py") for rel in files):
        MANIFEST.unlink(missing_ok=True)
        await msg.reply_text(f"✅ Сохранено файлов: {len(files)}.{note}")
        return
    await request_restart(update, context,
                          f"✅ Проверка пройдена, файлов: {len(files)}. Перезапускаюсь…{note}\n"
                          f"Если новая версия не стартует за {WATCHDOG_DELAY} с, вернётся прежняя.")

async def cmd_restart(update, context) -> None:
    MANIFEST.unlink(missing_ok=True)  # обычный перезапуск: откатывать нечего
    await request_restart(update, context, "Перезапускаюсь…")

async def cmd_env(update, context) -> None:
    arg = " ".join(context.args or [])
    if "=" not in arg:
        cur = read_env_file()
        lines = "\n".join(f"{k}={cur.get(k, '(по умолчанию)')}" for k in sorted(ENV_KEYS))
        await update.message.reply_text("Формат: /env КЛЮЧ=ЗНАЧЕНИЕ (бот сохранит в .env и перезапустится)\n\n" + lines)
        return
    key, value = (x.strip() for x in arg.split("=", 1))
    key = key.upper()
    if key not in ENV_KEYS:
        await update.message.reply_text("Менять можно только: " + ", ".join(sorted(ENV_KEYS)))
        return
    problem = bad_env_value(key, value)
    if problem:
        await update.message.reply_text(f"Не сохранено, {key}: {problem}.")
        return
    env_path = BASE / ".env"
    if env_path.exists():
        shutil.copyfile(env_path, BASE / ".env.bak")
    set_env_value(key, value)
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps({".env": ".env.bak"} if (BASE / ".env.bak").exists() else {}), "utf-8")
    await request_restart(update, context, f"Сохранено: {key}={value}. Перезапускаюсь…")
