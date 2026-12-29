"""Atomic, permission-restricted storage for MCP server configuration."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class MCPConfigStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, dict[str, Any]]:
        if self.path.is_symlink():
            raise ValueError("MCP config file must not be a symlink")
        if not self.path.exists():
            return {}
        raw = json.loads(self.path.read_text("utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("mcpServers", {}), dict):
            raise ValueError("MCP config must contain an object named 'mcpServers'")
        servers = raw.get("mcpServers", {})
        clean: dict[str, dict[str, Any]] = {}
        for name, cfg in servers.items():
            if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
                raise ValueError(f"invalid MCP server name: {name!r}")
            if not isinstance(cfg, dict):
                raise ValueError(f"MCP server configuration must be an object: {name}")
            clean[name] = cfg
        self._restrict_permissions()
        return clean

    def save(self, servers: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"mcpServers": servers}, ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=self.path.parent)
        tmp = Path(tmp_name)
        try:
            if os.name == "posix":
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
            self._restrict_permissions()
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            tmp.unlink(missing_ok=True)
            raise

    def _restrict_permissions(self) -> None:
        if os.name == "posix" and self.path.exists():
            self.path.chmod(0o600)


_FAKE_IP = ipaddress.ip_network("198.18.0.0/15")  # так отвечают DNS у VPN/прокси в режиме fake-ip


def _check_public_host(host: str) -> None:
    """Защита от SSRF: не даём подключаться к localhost и внутренним адресам."""
    error = "внутренние адреса запрещены (для доверенного локального сервера задайте MCP_ALLOW_PRIVATE=1)"
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not literal.is_global:
            raise ValueError(error)
        return
    if host.lower().rstrip(".") == "localhost" or host.lower().rstrip(".").endswith(".localhost"):
        raise ValueError(error)
    try:
        infos = socket.getaddrinfo(host, None)
    except (OSError, UnicodeError):
        return  # имя не разрешается: подключиться всё равно не получится
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global and ip not in _FAKE_IP:
            raise ValueError(error)


def validate_mcp_config(cfg: dict, sandbox_name: str, allow_host_stdio: bool = False,
                        allow_private: bool = False) -> None:
    """Validate MCP transports before launching a process or opening a URL.

    Host stdio can execute arbitrary programs with the bot's OS permissions, so
    it is opt-in. The default exception is docker exec into this app's sandbox.
    """
    if not isinstance(cfg, dict):
        raise ValueError("ожидался объект конфигурации")
    if "command" in cfg:
        command = cfg.get("command")
        args = cfg.get("args", [])
        if not isinstance(command, str) or not command.strip() or not isinstance(args, list):
            raise ValueError("для stdio нужны строка command и массив args")
        if not all(isinstance(item, str) for item in args):
            raise ValueError("все элементы args должны быть строками")
        envs = cfg.get("env") or {}
        if not isinstance(envs, dict) or any(
            not isinstance(k, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)
            or not isinstance(v, str) for k, v in envs.items()
        ):
            raise ValueError("env должен быть объектом строковых переменных окружения")

        executable = Path(command).name.lower()
        if executable in {"docker", "docker.exe"}:
            if sandbox_name not in args:
                raise ValueError("Docker MCP разрешён только через exec в штатную песочницу")
            container_index = args.index(sandbox_name)
            if len(args) <= container_index + 1 or args[0] != "exec" or "-i" not in args[:container_index]:
                raise ValueError("разрешён только интерактивный docker exec в штатную песочницу")
            if envs or cfg.get("cwd"):
                raise ValueError("для docker sandbox не задавайте host env или cwd")
            before = args[1:container_index]
            allowed_flags = {"-i", "-t", "-it", "-w", "--workdir", "-e", "--env"}
            workdir_set = False
            j = 0
            while j < len(before):
                flag = before[j]
                if flag not in allowed_flags:
                    raise ValueError(f"запрещённый аргумент docker: {flag}")
                if flag in {"-w", "--workdir"}:
                    if j + 1 >= len(before) or before[j + 1] != "/workspace":
                        raise ValueError("MCP-контейнер должен работать в /workspace")
                    workdir_set = True
                    j += 2
                elif flag in {"-e", "--env"}:
                    if j + 1 >= len(before) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", before[j + 1]):
                        raise ValueError("неверный параметр docker --env")
                    j += 2
                else:
                    j += 1
            if not workdir_set:
                raise ValueError("для MCP-контейнера обязательно задайте -w /workspace")
            return
        if not allow_host_stdio:
            raise ValueError(
                "запуск stdio-команд на хосте отключён. Используйте '/mcp_add имя sandbox …' "
                "или явно задайте MCP_ALLOW_HOST_STDIO=1 для доверенных серверов"
            )
        return

    transport = cfg.get("type", "http")
    url = cfg.get("url")
    if transport not in {"http", "sse"} or not isinstance(url, str):
        raise ValueError("транспорт должен быть http или sse, нужен url")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError("url должен быть HTTP(S) адресом без встроенных логина и пароля")
    headers = cfg.get("headers") or {}
    if not isinstance(headers, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) or "\r" in k + v or "\n" in k + v
        for k, v in headers.items()
    ):
        raise ValueError("headers должен быть объектом строк без переводов строк")
    if not allow_private:
        _check_public_host(parsed.hostname or "")
