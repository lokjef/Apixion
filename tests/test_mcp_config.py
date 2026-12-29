import json
import os
import tempfile
import unittest
from pathlib import Path

from mcp_config import MCPConfigStore, validate_mcp_config


class MCPConfigStoreTests(unittest.TestCase):
    def test_atomic_save_and_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "mcp_servers.json"
            store = MCPConfigStore(path)
            expected = {"demo": {"url": "https://example.test/mcp", "type": "http"}}
            store.save(expected)
            self.assertEqual(store.load(), expected)
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_rejects_invalid_structure_and_server_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mcp_servers.json"
            path.write_text(json.dumps({"mcpServers": {"bad name": {}}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                MCPConfigStore(path).load()
            path.write_text(json.dumps({"mcpServers": []}), encoding="utf-8")
            with self.assertRaises(ValueError):
                MCPConfigStore(path).load()


class MCPTransportValidationTests(unittest.TestCase):
    def test_remote_https_endpoint_is_allowed(self):
        validate_mcp_config({"type": "http", "url": "https://example.test/mcp"}, "kobold-agent-sandbox")

    def test_url_credentials_and_header_newlines_are_rejected(self):
        with self.assertRaises(ValueError):
            validate_mcp_config({"type": "http", "url": "https://user:pass@example.test/mcp"}, "sandbox")
        with self.assertRaises(ValueError):
            validate_mcp_config({"type": "http", "url": "https://example.test", "headers": {"X-Test": "a\nb"}}, "sandbox")

    def test_host_stdio_is_opt_in(self):
        cfg = {"command": "python", "args": ["server.py"]}
        with self.assertRaises(ValueError):
            validate_mcp_config(cfg, "kobold-agent-sandbox", allow_host_stdio=False)
        validate_mcp_config(cfg, "kobold-agent-sandbox", allow_host_stdio=True)

    def test_only_docker_exec_into_the_named_sandbox_is_allowed_by_default(self):
        safe = {"command": "docker", "args": ["exec", "-i", "-w", "/workspace", "kobold-agent-sandbox", "server"]}
        validate_mcp_config(safe, "kobold-agent-sandbox")
        unsafe = {"command": "docker", "args": ["run", "--privileged", "image"]}
        with self.assertRaises(ValueError):
            validate_mcp_config(unsafe, "kobold-agent-sandbox")
        with self.assertRaises(ValueError):
            validate_mcp_config(unsafe, "kobold-agent-sandbox", allow_host_stdio=True)
        other_container = {"command": "docker", "args": ["exec", "-i", "other-container", "server"]}
        with self.assertRaises(ValueError):
            validate_mcp_config(other_container, "kobold-agent-sandbox")


if __name__ == "__main__":
    unittest.main()
