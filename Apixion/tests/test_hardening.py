"""Отмена, подтверждения, квоты, SSRF, обновление, память."""
import asyncio
import io
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

TMP = tempfile.mkdtemp()
os.environ.update(WORKSPACE=TMP + "/ws", DATA_DIR=TMP + "/data", ALLOWED_USER_IDS="1,2", ADMIN_USER_IDS="1,2")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config  # noqa: E402
import core  # noqa: E402
import mcp_config  # noqa: E402
import rag  # noqa: E402
import storage  # noqa: E402
import updater  # noqa: E402


class Kobold:
    def __init__(self, axis=0):
        self.axis, self.aborted = axis, []

    async def embed(self, texts):
        return [config.normalize([1.0 if i == self.axis else 0.01 for i in range(3)]) for _ in texts]

    async def abort(self, key):
        self.aborted.append(key)


class Hub:
    servers: dict = {}
    executed = 0

    def is_read_only(self, tool):
        return tool == "s.read"

    async def execute(self, tool, args):
        self.executed += 1
        return "ok"


def agent():
    store = storage.Store(Path(tempfile.mkdtemp()) / "a.db", 1)
    return core.Agent(Kobold(), None, Hub(), store)


class ApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_write_needs_approval(self):
        a, asked = agent(), []

        async def no(text):
            asked.append(text)
            return False
        ctx = core.TurnCtx(None, 1, approve=no)
        self.assertIn("did not allow", await a.call_tool("mcp_execute", {"tool": "s.delete"}, ctx))
        self.assertEqual(await a.call_tool("mcp_execute", {"tool": "s.read"}, ctx), "ok")
        self.assertEqual((len(asked), a.hub.executed), (1, 1))

    async def test_tainted_turn_blocks_memory_without_user(self):
        a = agent()
        ctx = core.TurnCtx(None, 1, tainted=True)
        self.assertIn("confirmation", await a.call_tool("memory_save", {"text": "x"}, ctx))
        self.assertEqual(a.rag.memories(1), [])


class CancelTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_stops_running_task(self):
        a = agent()
        tid = a.store.add_task(1, "once", "", "p", 1.0)
        st = a.running[tid] = core.ChatState(1, genkey="KCPPabc")
        self.assertTrue(await a.cancel_task(tid, 1))
        self.assertTrue(st.cancel)
        self.assertEqual(a.kobold.aborted, ["KCPPabc"])
        self.assertFalse(await a.cancel_task(tid, 1))


class IndexAndRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_index_file_tool(self):
        a = agent()
        p = config.safe_path("/workspace/book.md", 1)
        p.write_text("Rules of the game", "utf-8")

        async def index(name, path, data):
            count, _ = await a.rag.add_document(1, name, data.decode())
            return f"; indexed for doc_search: {count} parts", ""
        result = await a.call_tool("index_file", {"path": "/workspace/book.md"}, core.TurnCtx(None, 1, index=index))
        self.assertTrue(result.startswith("Indexed"), result)
        self.assertEqual(a.rag.documents(1)[0][1], "book.md")

    async def test_generation_failure_is_retried_with_shorter_context(self):
        a, calls = agent(), []

        async def chat(messages, **kwargs):
            calls.append(len(str(messages)))
            if len(calls) == 1:
                raise RuntimeError("Kobold 500: The model failed to generate a response.")
            return {"message": {"content": "ok"}}
        a.kobold.chat = chat
        st = core.ChatState(1, history=[{"role": "tool", "content": "x" * 7000, "tool_call_id": "c"}])
        self.assertEqual((await a._generate(st))["message"]["content"], "ok")
        self.assertLess(calls[1], calls[0])


class FitTests(unittest.TestCase):
    def test_long_single_turn_does_not_loop_forever(self):
        a = agent()
        a.budget = lambda st: 100  # заведомо не влезет
        st = core.ChatState(1, history=[{"role": "user", "content": "q"}] + [
            {"role": "tool", "content": "x" * 7000, "tool_call_id": str(i)} for i in range(3)])
        worker = threading.Thread(target=lambda: asyncio.run(a.fit(st)), daemon=True)
        worker.start()
        worker.join(5)
        self.assertFalse(worker.is_alive(), "fit() зациклился")
        self.assertTrue(all(len(m["content"]) <= 600 for m in st.history[1:]))


class UndoTests(unittest.TestCase):
    def test_undo_removes_last_exchange(self):
        a = agent()
        a.state(1).history = [
            {"role": "user", "content": "one"}, {"role": "assistant", "content": "1"},
            {"role": "user", "content": "two"}, {"role": "user", "internal": True, "content": "sys"},
            {"role": "assistant", "content": "loop"}]
        self.assertEqual(a.undo(1), "two")
        self.assertEqual([m["content"] for m in a.state(1).history], ["one", "1"])
        self.assertEqual(a.undo(1), "one")
        self.assertIsNone(a.undo(1))


class LongTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_many_steps_in_one_turn_fit_budget(self):
        a = agent()
        a.budget = lambda st: 3000

        async def summarize(old, removed):
            return "summary"
        a.summarize = summarize
        history = [{"role": "user", "content": "task"}]
        for i in range(127):
            history += [{"role": "assistant", "content": None, "tool_calls": [
                {"id": str(i), "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": str(i), "content": "x" * 3000}]
        st = core.ChatState(1, history=history)
        await a.fit(st)
        self.assertLessEqual(sum(config.est_msg(m) for m in st.history), 3000)
        self.assertEqual(st.history[0]["content"], "task")
        self.assertEqual(st.history[1]["tool_calls"][0]["id"], st.history[2]["tool_call_id"])
        self.assertEqual(st.history[-1]["tool_call_id"], "126")
        self.assertEqual(st.summary, "summary")


class ContinueTests(unittest.IsolatedAsyncioTestCase):
    async def test_next_message_keeps_recent_steps_of_long_turn(self):
        a = agent()
        a.budget = lambda st: 3000

        async def summarize(old, removed):
            return old  # сжатие не удалось
        a.summarize = summarize
        history = [{"role": "user", "content": "task"}]
        for i in range(100):
            history += [{"role": "assistant", "content": None, "tool_calls": [
                {"id": str(i), "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": str(i), "content": "x" * 3000}]
        st = core.ChatState(1, history=history + [{"role": "user", "content": "continue"}])
        await a.fit(st)
        self.assertEqual([st.history[0]["content"], st.history[-1]["content"]], ["task", "continue"])
        self.assertEqual(st.history[-2]["tool_call_id"], "99")
        self.assertIn("dropped", st.summary)


class GuardTests(unittest.TestCase):
    def test_quota(self):
        root = Path(tempfile.mkdtemp())
        (root / "f").write_bytes(b"x" * 2000)
        with mock.patch.object(config, "MIN_FREE_MB", 0):
            self.assertIsNone(config.disk_problem(root))
            with mock.patch.object(config, "SB_DISK_MB", 0):
                self.assertIsNotNone(config.disk_problem(root))

    def test_private_urls_rejected(self):
        for url in ("http://127.0.0.1:1", "http://localhost/x", "http://192.168.1.1", "http://[::1]/",
                    "http://169.254.169.254/"):
            with self.assertRaises(ValueError, msg=url):
                mcp_config.validate_mcp_config({"url": url}, "sb")
            mcp_config.validate_mcp_config({"url": url}, "sb", allow_private=True)


class UpdateTests(unittest.TestCase):
    def test_zip_of_whole_folder(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name in ("teleg/agent.py", "teleg/agent.py.bak", "teleg/mcp_servers.json", "teleg/tests/test_x.py"):
                z.writestr(name, "x")
        self.assertEqual(sorted(updater.read_update("u.zip", buf.getvalue())), ["agent.py", "tests/test_x.py"])

    def test_failed_install_restores_old_files(self):
        base = Path(tempfile.mkdtemp())
        (base / "a.py").write_text("old a")
        (base / "b.py").write_text("old b")
        real, calls = os.replace, []

        def flaky(src, dst):
            calls.append(dst)
            if len(calls) == 2:
                raise OSError("disk full")
            real(src, dst)
        with mock.patch.multiple(updater, BASE=base, BACKUP=base / ".backup", MANIFEST=base / "m.json",
                                 INSTALLING=base / ".installing"), mock.patch.object(updater.os, "replace", flaky):
            with self.assertRaises(OSError):
                updater.install_files({"a.py": b"new a", "b.py": b"new b"})
        self.assertEqual((base / "a.py").read_text(), "old a")
        self.assertFalse((base / ".installing").exists())


class RagTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_change_with_same_size_rebuilds_vectors(self):
        a = agent()
        await a.rag.save_memory(1, "кот спит")
        before = a.store.db.execute("SELECT emb FROM memories").fetchone()[0]
        a.kobold.axis, a.rag._checked = 1, 0.0
        await a.rag.search_memory(1, "кот")
        self.assertNotEqual(a.store.db.execute("SELECT emb FROM memories").fetchone()[0], before)

    def test_stopwords_do_not_score(self):
        self.assertEqual(rag.keyword_scores("что для меня", ["для меня что"]), [0.0])


if __name__ == "__main__":
    unittest.main()
