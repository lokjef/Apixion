"""Песочницы Docker."""
from __future__ import annotations

import asyncio
import os
import shutil
import time
import hashlib
from typing import Optional

from config import (
    ADMINS,
    BASE,
    LAYOUT,
    MAX_EXEC_BYTES,
    MCP_HOME,
    MIN_FREE_MB,
    SB_DISK_MB,
    SB_MAX_FILES,
    SB_USER_NET,
    SB_CPUS,
    SB_IDLE,
    SB_IMAGE,
    SB_MEM,
    SB_NAME,
    SB_NET,
    SHARED,
    SHARED_SKILLS,
    USERS_DIR,
    clip,
    dir_usage,
    log,
    prepare_shared,
)
from security import user_root


DISK_POLL = 3.0

# Песочница (Docker)
class Sandbox:
    """Контейнер на каждого пользователя (закрывается после простоя) + общий контейнер для MCP-серверов."""

    def __init__(self) -> None:
        self.last_used: dict[str, float] = {}
        self.busy: dict[str, int] = {}
        self._reaper: Optional[asyncio.Task] = None
        self._build_lock = asyncio.Lock()

    @staticmethod
    def name(owner: Optional[int] = None) -> str:
        return SB_NAME if owner is None else f"{SB_NAME}-{owner}"

    async def _docker(self, *args: str, timeout: float = 60) -> tuple[int, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker", *args,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
        except FileNotFoundError:
            return 127, "Docker not found. Docker must be installed and the `docker` command available."
        head, tail, dropped = bytearray(), bytearray(), 0

        async def drain() -> None:
            nonlocal dropped
            half = MAX_EXEC_BYTES // 2
            while chunk := await proc.stdout.read(65536):
                room = half - len(head)
                if room > 0:
                    head.extend(chunk[:room])
                    chunk = chunk[room:]
                tail.extend(chunk)
                if len(tail) > half:
                    dropped += len(tail) - half
                    del tail[:-half]
            await proc.wait()

        def collected() -> str:
            gap = f"\n…[{dropped} bytes skipped]…\n".encode() if dropped else b""
            return bytes(head + gap + tail).decode("utf-8", "replace")

        try:
            await asyncio.wait_for(drain(), timeout)
        except asyncio.TimeoutError:
            log.warning("docker %s: нет ответа %s с, прерываю", args[0], timeout)
            proc.kill()
            try:  # wait() ждёт и закрытия каналов: если их держит другой процесс, не виснем навсегда
                await asyncio.wait_for(proc.wait(), 10)
            except asyncio.TimeoutError:
                log.error("docker %s: процесс не завершился. Перезапустите Docker Desktop", args[0])
            return 124, collected() + "\n(docker: timeout)"
        return proc.returncode or 0, collected()

    @staticmethod
    def dockerfile_digest() -> str:
        dockerfile = BASE / "Dockerfile.sandbox"
        if not dockerfile.is_file():
            raise RuntimeError("Dockerfile.sandbox отсутствует")
        return hashlib.sha256(dockerfile.read_bytes()).hexdigest()

    async def image_state(self) -> str:
        """missing | stale (Dockerfile изменился после сборки) | current"""
        rc, label = await self._docker(
            "image", "inspect", "-f", '{{index .Config.Labels "kobold.dockerfile.sha256"}}', SB_IMAGE)
        if rc != 0:
            return "missing"
        return "current" if label.strip() == self.dockerfile_digest() else "stale"

    async def ensure_image(self, rebuild: bool = False) -> str:
        """Возвращает ID образа. Отсутствующий собирает сразу, устаревший только при rebuild=True:
        иначе любая команда ждала бы долгую сборку, а сбой сборки ломал бы рабочую песочницу."""
        async with self._build_lock:
            state = await self.image_state()
            if state == "missing" or (state == "stale" and rebuild):
                log.info("Собираю образ песочницы %s (несколько минут)…", SB_IMAGE)
                rc, out = await self._docker(
                    "build", "--label", f"kobold.dockerfile.sha256={self.dockerfile_digest()}",
                    "-t", SB_IMAGE, "-f", str(BASE / "Dockerfile.sandbox"), str(BASE), timeout=1800)
                if rc != 0:
                    raise RuntimeError("Не удалось собрать образ песочницы:\n" + out[-1500:])
            rc, image_id = await self._docker("image", "inspect", "-f", "{{.Id}}", SB_IMAGE)
            if rc != 0 or not image_id.strip():
                raise RuntimeError("Docker не вернул ID образа. Запущен ли Docker?")
            return image_id.strip()

    async def ensure_container(self, owner: Optional[int] = None) -> None:
        """owner=None — общий контейнер MCP (его /workspace закрыт от пользователей)."""
        name = self.name(owner)
        if SHARED.is_symlink():
            raise RuntimeError("shared workspace root must not be a symlink")
        prepare_shared()
        if os.name == "posix":
            SHARED.chmod(0o700)
        image_id = await self.ensure_image()
        host = MCP_HOME if owner is None else user_root(USERS_DIR, owner)
        host.mkdir(parents=True, exist_ok=True)
        (host / ".home").mkdir(exist_ok=True)
        if owner is not None:
            (host / "inbox").mkdir(exist_ok=True)
        rc, out = await self._docker(
            "inspect", "-f", '{{.State.Running}}|{{index .Config.Labels "kobold.layout"}}|{{.Image}}', name)
        if rc == 0:
            running, _, rest = out.strip().partition("|")
            layout, _, container_image = rest.partition("|")
            # новый образ подхватывают только свободные личные контейнеры: в общем живут MCP-серверы
            outdated = container_image != image_id and owner is not None and self.busy.get(name, 0) <= 1
            if layout != LAYOUT or outdated:
                await self._docker("rm", "-f", name)
            else:
                if running != "true":
                    rc, out = await self._docker("start", name)
                    if rc != 0:
                        raise RuntimeError(f"не удалось запустить песочницу: {out.strip()}")
                return
        # пишут в /shared администратор и MCP; общие навыки меняет только администратор
        shared_mode = "rw" if owner is None or owner in ADMINS else "ro"
        network = SB_NET if owner is None or owner in ADMINS else SB_USER_NET
        args = [
            "run", "-d", "--init", "--name", name, "--network", network, "--label", f"kobold.layout={LAYOUT}",
            "--memory", SB_MEM, "--memory-swap", SB_MEM, "--cpus", SB_CPUS,
            "--pids-limit", "512", "--ulimit", "nofile=1024:1024",
            "--ulimit", f"fsize={SB_DISK_MB * 1024 * 1024}",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m",
            "-v", f"{host}:/workspace", "-v", f"{SHARED}:/shared:{shared_mode}", "-w", "/workspace",
            "-e", "HOME=/workspace/.home",
            "-e", "PYTHONUSERBASE=/workspace/.local",
            "-e", "PIP_CACHE_DIR=/tmp/pip-cache",
            "-e", "PATH=/workspace/.local/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin",
        ]
        if hasattr(os, "getuid"):
            args += ["--user", f"{os.getuid()}:{os.getgid()}"]
        if owner not in ADMINS:  # общие навыки нельзя подменить из чужой песочницы
            args += ["-v", f"{SHARED_SKILLS}:/shared/skills:ro"]
        args.append(SB_IMAGE)
        rc, out = await self._docker(*args, timeout=120)
        if rc != 0:
            raise RuntimeError(f"не удалось создать песочницу: {out.strip()}")

    async def exec(self, command: str, timeout: int = 60, owner: Optional[int] = None) -> str:
        name = self.name(owner)
        self.busy[name] = self.busy.get(name, 0) + 1
        try:
            await self.ensure_container(owner)
            timeout = max(1, min(int(timeout or 60), 600))
            host = MCP_HOME if owner is None else user_root(USERS_DIR, owner)
            roots = [host, SHARED] if owner is None or owner in ADMINS else [host]
            free = shutil.disk_usage(BASE).free
            if free < MIN_FREE_MB * 1024 * 1024:
                return f"ERROR: на диске меньше {MIN_FREE_MB} МБ свободного места, команда не запущена."
            # уже переполненную папку не блокируем (иначе нечем удалить), но расти ей нельзя
            limits = []
            for root in roots:
                size, count = await asyncio.to_thread(dir_usage, root)
                limits.append((root, max(size, SB_DISK_MB * 1024 * 1024), max(count, SB_MAX_FILES)))
            killed: list[str] = []
            watcher = asyncio.create_task(self._watch_disk(name, limits, killed))
            try:
                rc, out = await self._docker(
                    "exec", "-w", "/workspace", name,
                    "timeout", "-k", "5", str(timeout), "bash", "-c", command,
                    timeout=timeout + 15,
                )
            finally:
                if killed:
                    await watcher  # дождаться удаления контейнера, иначе следующая команда его «увидит»
                else:
                    watcher.cancel()
            if killed:
                return f"ERROR: команда остановлена, {killed[0]}.\n{clip(out)}"
        finally:
            self.busy[name] -= 1
            if owner is not None:  # общий контейнер MCP не закрываем: в нём живут MCP-серверы
                self.last_used[name] = time.time()
        note = f"\n(time limit of {timeout}s exceeded, process killed)" if rc == 124 else ""
        return f"[exit {rc}]\n{clip(out)}{note}"

    async def _watch_disk(self, name: str, limits: list, killed: list) -> None:
        """Пока идёт команда, следит за объёмом. Это не жёсткая квота: быстрая запись может проскочить."""
        while True:
            await asyncio.sleep(DISK_POLL)
            reason = ""
            if shutil.disk_usage(BASE).free < MIN_FREE_MB * 1024 * 1024:
                reason = "на диске кончается место"
            for root, max_bytes, max_files in limits:
                size, count = await asyncio.to_thread(dir_usage, root)
                if size > max_bytes or count > max_files:
                    reason = "превышена квота папки (объём или число файлов)"
            if reason:
                killed.append(reason)
                await self._docker("rm", "-f", name)
                return

    async def reset(self, owner: Optional[int] = None) -> str:
        name = self.name(owner)
        await self._docker("rm", "-f", name)
        self.last_used.pop(name, None)
        return "Песочница удалена, пересоздастся при следующем запуске кода (файлы в /workspace сохранены)."

    async def reap_idle(self, now: Optional[float] = None) -> list[str]:
        """Закрывает пользовательские песочницы, простоявшие дольше SANDBOX_IDLE_MINUTES."""
        if SB_IDLE <= 0:
            return []
        now = now or time.time()
        closed = []
        for name, ts in list(self.last_used.items()):
            if self.busy.get(name, 0) == 0 and now - ts > SB_IDLE * 60:
                await self._docker("rm", "-f", name)
                self.last_used.pop(name, None)
                closed.append(name)
                log.info("Песочница %s закрыта после простоя", name)
        return closed

    def start_reaper(self) -> None:
        async def loop() -> None:
            try:
                while True:
                    await asyncio.sleep(60)
                    await self.reap_idle()
            except asyncio.CancelledError:
                pass
        self._reaper = asyncio.create_task(loop())

    async def cleanup(self, include_mcp: bool = False) -> None:
        """Удаляет контейнеры пользователей (и при include_mcp общий). Файлы остаются в папках."""
        rc, out = await self._docker("ps", "-a", "--filter", f"name={SB_NAME}-", "--format", "{{.Names}}")
        names = [n.strip() for n in out.splitlines() if n.strip().startswith(SB_NAME + "-")] if rc == 0 else []
        if include_mcp:
            names.append(SB_NAME)
        for n in names:
            await self._docker("rm", "-f", n)
        self.last_used.clear()

    async def shutdown(self) -> None:
        if self._reaper:
            self._reaper.cancel()
        await self.cleanup(include_mcp=True)
