"""Подключение MCP-серверов."""
from __future__ import annotations

import asyncio
import json
import re
from array import array
from typing import Any, Optional

from config import (
    MCP_ALLOW_HOST_STDIO,
    MCP_ALLOW_PRIVATE,
    MCP_CONFIG,
    SB_NAME,
    clip,
    dot,
    log,
)
from kobold import Kobold
from mcp_config import MCPConfigStore, validate_mcp_config


# MCP: подключение серверов + мета-инструменты mcp_search / mcp_execute
try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.sse import sse_client
    from mcp.client.stdio import stdio_client

    try:
        from mcp.client.streamable_http import streamablehttp_client
    except ImportError:  # более новые версии SDK
        from mcp.client.streamable_http import streamable_http_client as streamablehttp_client
    MCP_OK = True
except Exception as _e:  # noqa: BLE001
    MCP_OK = False
    log.warning("Пакет mcp недоступен (%s): MCP отключён", _e)

SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")

def _unwrap_group(e: BaseException) -> BaseException:
    """Достаёт первую вложенную ошибку из ExceptionGroup (anyio/MCP оборачивают ошибки в неё)."""
    subs = getattr(e, "exceptions", None)
    while subs:
        e = subs[0]
        subs = getattr(e, "exceptions", None)
    return e

class MCPServer:
    """Одно подключение. Живёт в своей задаче: так корректно закрываются контексты anyio."""

    def __init__(self, name: str, cfg: dict) -> None:
        self.name, self.cfg = name, cfg
        self.session: Optional["ClientSession"] = None
        self.tools: list = []
        self.error: Optional[str] = None
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: Optional[asyncio.Task] = None

    def _transport(self):
        c = self.cfg
        if "command" in c:
            params = StdioServerParameters(
                command=c["command"], args=c.get("args", []),
                env=c.get("env") or None, cwd=c.get("cwd"),
            )
            return stdio_client(params)
        headers = c.get("headers") or None
        if c.get("type") == "sse":
            return sse_client(c["url"], headers=headers)
        return streamablehttp_client(c["url"], headers=headers)

    async def _run(self) -> None:
        try:
            async with self._transport() as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    self.tools = list((await session.list_tools()).tools)
                    self.session = session
                    self._ready.set()
                    await self._stop.wait()
        except Exception as e:  # noqa: BLE001
            root = _unwrap_group(e)  # anyio оборачивает ошибку в ExceptionGroup, нужна сама причина
            self.error = f"{type(root).__name__}: {root or repr(root)}"
            log.error("MCP %s: %s", self.name, self.error)
        finally:
            self.session = None
            self._ready.set()

    async def start(self, timeout: float = 60) -> None:
        self._task = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except asyncio.TimeoutError:
            self.error = "таймаут подключения"
        if self.error:
            raise RuntimeError(self.error)

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, 10)
            except Exception:  # noqa: BLE001
                self._task.cancel()

def tool_signature(tool) -> str:
    schema = getattr(tool, "inputSchema", None) or {}
    required = set(schema.get("required", []))
    parts = []
    for k, v in (schema.get("properties") or {}).items():
        t = v.get("type", "any")
        t = "|".join(t) if isinstance(t, list) else t
        desc = (v.get("description") or "")[:80]
        parts.append(f"{k}{'*' if k in required else ''}: {t}" + (f" ({desc})" if desc else ""))
    return ", ".join(parts) or "no arguments"

class MCPHub:
    def __init__(self, kobold: Kobold) -> None:
        self.kobold = kobold
        self.config_store = MCPConfigStore(MCP_CONFIG)
        self.cfg: dict[str, dict] = {}
        self.servers: dict[str, MCPServer] = {}
        self.failed: dict[str, str] = {}
        self._vec: dict[str, array] = {}

    # --- конфиг -----------------------------------------------------------
    def load(self) -> None:
        try:
            self.cfg = self.config_store.load()
        except Exception as e:  # noqa: BLE001
            self.cfg = {}
            log.error("Не удалось прочитать %s: %s", MCP_CONFIG, e)

    def save(self) -> None:
        self.config_store.save(self.cfg)

    async def _connect(self, name: str) -> None:
        srv = MCPServer(name, self.cfg[name])
        try:
            validate_mcp_config(self.cfg[name], SB_NAME, MCP_ALLOW_HOST_STDIO, MCP_ALLOW_PRIVATE)
            await srv.start()
            self.servers[name] = srv
            self.failed.pop(name, None)
            self._vec = {k: v for k, v in self._vec.items() if not k.startswith(name + ".")}
        except Exception as e:  # noqa: BLE001
            self.failed[name] = str(e)
            await srv.stop()

    async def start_all(self) -> None:
        self.load()
        if not MCP_OK:
            return
        await asyncio.gather(*(self._connect(n) for n in self.cfg))

    async def stop_all(self) -> None:
        await asyncio.gather(*(s.stop() for s in self.servers.values()), return_exceptions=True)

    async def add(self, name: str, cfg: dict) -> str:
        if not MCP_OK:
            return "Пакет mcp не установлен (pip install mcp)."
        if not SERVER_NAME_RE.match(name):
            return "Имя сервера: только латиница, цифры, _ и -."
        try:
            validate_mcp_config(cfg, SB_NAME, MCP_ALLOW_HOST_STDIO, MCP_ALLOW_PRIVATE)
        except ValueError as e:
            return f"Недопустимая конфигурация MCP: {e}"
        if name in self.servers:
            await self.servers.pop(name).stop()
        self.cfg[name] = cfg
        await self._connect(name)
        self.save()
        if name in self.failed:
            return f"Сохранено, но подключиться не удалось: {self.failed[name]}"
        return f"Подключено: {name}, инструментов: {len(self.servers[name].tools)}"

    async def remove(self, name: str) -> str:
        if name not in self.cfg:
            return "Нет такого сервера."
        if name in self.servers:
            await self.servers.pop(name).stop()
        self.cfg.pop(name)
        self.failed.pop(name, None)
        self.save()
        return f"Удалён: {name}"

    def describe(self) -> str:
        if not self.cfg:
            return "MCP-серверы не подключены."
        lines = []
        for n in self.cfg:
            if n in self.servers:
                lines.append(f"✅ {n}: {len(self.servers[n].tools)} инстр.")
            else:
                lines.append(f"❌ {n}: {self.failed.get(n, 'не запущен')}")
        return "\n".join(lines)

    # --- search() / execute() --------------------------------------------
    def _all_tools(self) -> list[tuple[str, Any]]:
        return [(f"{s.name}.{t.name}", t) for s in self.servers.values() for t in s.tools]

    async def search(self, query: str, limit: int = 6) -> str:
        tools = self._all_tools()
        if not tools:
            return "No MCP servers connected or they have no tools."
        q_words = set(re.findall(r"\w+", query.lower()))
        score: dict[str, float] = {}
        for tid, t in tools:
            words = set(re.findall(r"\w+", f"{tid} {t.description or ''}".lower()))
            score[tid] = len(q_words & words) / max(1, len(q_words))
        try:  # смысловой поиск через embedding-модель Kobold
            missing = [(tid, t) for tid, t in tools if tid not in self._vec]
            if missing:
                docs = [f"{tid}: {(t.description or '')[:500]}" for tid, t in missing]
                for (tid, _), v in zip(missing, await self.kobold.embed(docs)):
                    self._vec[tid] = v
            qv = (await self.kobold.embed([query]))[0]
            for tid in score:
                score[tid] = 0.7 * dot(qv, self._vec[tid]) + 0.3 * score[tid]
        except Exception as e:  # noqa: BLE001
            log.warning("mcp_search без embeddings: %s", e)
        by_id = dict(tools)
        out = []
        for tid in sorted(score, key=score.get, reverse=True)[:limit]:
            t = by_id[tid]
            desc = " ".join((t.description or "").split())[:300]
            out.append(f"• {tid} — {desc}\n  arguments: {tool_signature(t)}  (* = required)")
        return "\n".join(out)

    def is_read_only(self, tool_id: str) -> bool:
        """Сервер сам пометил инструмент как только читающий."""
        sname, _, tname = tool_id.partition(".")
        srv = self.servers.get(sname)
        tool = next((t for t in srv.tools if t.name == tname), None) if srv else None
        return getattr(getattr(tool, "annotations", None), "readOnlyHint", None) is True

    async def execute(self, tool_id: str, arguments: Any) -> str:
        if "." not in tool_id:
            return "ERROR: id must look like server.tool (see mcp_search)."
        sname, tname = tool_id.split(".", 1)
        srv = self.servers.get(sname)
        if not srv or not srv.session:
            return f"ERROR: server '{sname}' is not connected. Available: {', '.join(self.servers) or 'none'}."
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except Exception:  # noqa: BLE001
                return "ERROR: arguments must be a JSON object."
        arguments = arguments or {}
        tool = next((t for t in srv.tools if t.name == tname), None)
        if tool is None:
            return f"ERROR: server {sname} has no tool {tname}. Run mcp_search."
        missing = [k for k in (tool.inputSchema or {}).get("required", []) if k not in arguments]
        if missing:
            return f"ERROR: missing required arguments: {', '.join(missing)}"
        result = await asyncio.wait_for(srv.session.call_tool(tname, arguments), 180)
        parts = []
        for c in result.content:
            kind = getattr(c, "type", None)
            if kind == "text":
                parts.append(c.text)
            elif kind == "image":
                parts.append("[image content omitted: images are not supported]")
            else:
                parts.append(clip(str(c), 500))
        text = "\n".join(parts) or "(empty response)"
        return clip(("ERROR: " if result.isError else "") + text)
