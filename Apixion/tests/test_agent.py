"""Цикл агента, RAG, обновление: без Telegram, Docker и настоящей модели."""
import asyncio
import io
import os
import sys
import tempfile
import time
import unittest
import zipfile
from array import array
from pathlib import Path
from types import SimpleNamespace

_TMP = tempfile.mkdtemp()
os.environ.update(WORKSPACE=_TMP + "/ws", DATA_DIR=_TMP + "/data", ALLOWED_USER_IDS="1,2", ADMIN_USER_IDS="1,2", TOOL_MODE="native")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Other unittest modules may import scheduler/config before this module is
# discovered. Reload config after setting test environment so ALLOWED and
# other import-time settings are deterministic on every OS/discovery order.
import importlib  # noqa: E402
from unittest import mock  # noqa: E402
import config  # noqa: E402
# Importing config for the first time may already have loaded the real .env.
# Re-apply isolated test identities after that import, then reload without dotenv.
os.environ.update(ALLOWED_USER_IDS="1,2", ADMIN_USER_IDS="1,2")
# The real project .env is found in a parent directory of the updater's
# temporary candidate directory. Prevent it from overriding test identities.
# This keeps ALLOWED_USER_IDS deterministic on Windows and Linux alike.
with mock.patch("dotenv.load_dotenv", return_value=False):
    config = importlib.reload(config)
# telegram_ui imports ALLOWED by value; reload it after the isolated config
# so a module imported earlier during test discovery cannot retain stale IDs.
import core, rag, sandbox, skills_lib, storage, telegram_ui, updater  # noqa: E402
telegram_ui = importlib.reload(telegram_ui)

a = SimpleNamespace(**{k: v for m in (config, core, rag, sandbox, skills_lib, storage, telegram_ui, updater) for k, v in vars(m).items() if not k.startswith("__")})

WORDS = ["кот", "мурзи", "пицц", "отпус", "бюдже", "серве"]


class FakeKobold:
    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    async def chat(self, messages, **kwargs):
        self.seen.append(messages)
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply()
        return {"message": {"content": reply}} if isinstance(reply, str) else {"message": reply}

    async def embed(self, texts):
        return [a.normalize([float(w in a.tokens(t)) for w in WORDS] + [0.05]) for t in texts]


class Hub:
    servers: dict = {}


def make(*replies):
    store = a.Store(Path(tempfile.mkdtemp()) / "a.db", 1)
    kobold = FakeKobold(*replies)
    return a.Agent(kobold, None, Hub(), store), kobold


def call(name, args):
    return {"content": None, "tool_calls": [{"id": "c1", "function": {"name": name, "arguments": args}}]}


class LoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_call_inside_think_is_not_executed(self):
        agent, _ = make("<think><tool_call>\n<function=memory_save>\n<parameter=text>\nx\n</parameter>\n"
                        "</function>\n</tool_call></think>Ответ")
        answer = await agent.run_turn(agent.state(1), a.TurnCtx(None, 1), "привет")
        self.assertEqual(answer, "Ответ")
        self.assertEqual(agent.rag.memories(1), [])

    def test_think_tags_inside_parameter_are_kept(self):
        raw = "<tool_call>\n<function=write_file>\n<parameter=content>\na </think> b\n</parameter>\n</function>\n</tool_call>"
        self.assertEqual(a.drop_reasoning(raw), raw)
        self.assertEqual(a.drop_reasoning("plan</think>" + raw), raw)

    async def test_reset_during_turn_does_not_crash(self):
        agent, kobold = make()
        kobold.replies.append(lambda: agent.reset(1) or "ok")
        self.assertEqual(await agent.run_turn(agent.state(1), a.TurnCtx(None, 1), "привет"), "ok")

    async def test_model_error_keeps_history_consistent(self):
        def boom():
            raise RuntimeError("down")
        agent, _ = make(boom)
        with self.assertRaises(RuntimeError):
            await agent.run_turn(agent.state(1), a.TurnCtx(None, 1), "привет")
        self.assertEqual(agent.state(1).history[-1]["role"], "assistant")

    async def test_scheduled_failure_after_tool_is_marked_uncertain(self):
        def boom():
            raise RuntimeError("model disconnected")
        agent, _ = make(call("memory_save", {"text": "важный факт"}), boom)
        with self.assertRaises(a.ScheduledTaskUncertainError):
            await agent.run_scheduled(None, 7, 1, "сохрани факт")
        self.assertTrue(agent.rag.memories(1))

    async def test_one_system_message_after_read_skill(self):
        agent, kobold = make(call("read_skill", {"name": "coding"}), "готово")
        await agent.run_turn(agent.state(1), a.TurnCtx(None, 1), "напиши код")
        roles = [m["role"] for m in kobold.seen[-1]]
        self.assertEqual(roles.count("system"), 1)
        self.assertIn("Coding workflow", kobold.seen[-1][-1]["content"])
        self.assertNotIn("Coding workflow", str(agent.state(1).history))

    async def test_prefix_is_stable_between_turns(self):
        agent, kobold = make("раз", "два")
        for text in ("первое", "второе"):
            await agent.run_turn(agent.state(1), a.TurnCtx(None, 1), text)
        first, second = kobold.seen
        self.assertEqual(second[:len(first)], first)
        self.assertIn("Current time", first[-1]["content"])


class RagTests(unittest.IsolatedAsyncioTestCase):
    async def test_memory_is_recalled_automatically(self):
        agent, kobold = make("ок")
        await agent.rag.save_memory(1, "Кота зовут Мурзик")
        await agent.rag.save_memory(1, "Любит пиццу")
        await agent.run_turn(agent.state(1), a.TurnCtx(None, 1), "как там мой кот Мурзик?")
        sent = kobold.seen[0][-1]["content"]
        self.assertIn("Кота зовут Мурзик", sent)
        self.assertNotIn("пиццу", sent)

    async def test_duplicate_replaced_and_owner_isolated(self):
        agent, _ = make()
        await agent.rag.save_memory(1, "Кота зовут Мурзик")
        await agent.rag.save_memory(1, "Кота зовут Мурзик!")
        self.assertEqual(len(agent.rag.memories(1)), 1)
        rid = agent.rag.memories(1)[0][0]
        self.assertFalse(agent.rag.delete_memory(2, rid))
        self.assertEqual(await agent.rag.search_memory(2, "кот"), [])

    async def test_documents(self):
        agent, _ = make()
        text = ("Отчёт про отпуск.\n\n" * 80) + "Бюджет на сервер: 500."
        count, truncated = await agent.rag.add_document(1, "план.txt", text)
        self.assertGreater(count, 1)
        self.assertFalse(truncated)
        hits = await agent.rag.search_documents(1, "какой бюджет на сервер")
        self.assertIn("500", hits[0].text)
        await agent.rag.add_document(1, "план.txt", "Новая версия")
        self.assertEqual(len(agent.rag.documents(1)), 1)

    async def test_stale_vectors_are_rebuilt(self):
        agent, _ = make()
        agent.store.add_memory("Кот спит", array("f", [1.0, 0.0]), 1)
        hits = await agent.rag.search_memory(1, "кот")
        self.assertIsNotNone(hits[0].cos)

    def test_docx_and_chunks(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("word/document.xml", "<w:p><w:t>Привет &amp; пока</w:t></w:p>")
        self.assertEqual(a.docx_text(buf.getvalue()).strip(), "Привет & пока")
        self.assertTrue(all(len(c) <= a.CHUNK_CHARS for c in a.chunk_text("слово " * 2000)))


class UpdateAndSettingsTests(unittest.IsolatedAsyncioTestCase):
    def test_env_validation(self):
        self.assertIsNotNone(a.bad_env_value("CTX_SIZE", "abc"))
        self.assertIsNotNone(a.bad_env_value("TOOL_MODE", "x"))
        self.assertIsNone(a.bad_env_value("CTX_SIZE", "16384"))
        os.environ["CTX_SIZE"] = "abc"
        try:
            self.assertEqual(a.setting("CTX_SIZE", 32768), 32768)
        finally:
            del os.environ["CTX_SIZE"]

    def test_zip_rejects_secrets_and_traversal(self):
        for bad in (".env", "../x.py", "/etc/x.py", "mcp_servers.json", "data/agent.db"):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr(bad, "x")
            with self.assertRaises(ValueError, msg=bad):
                a.read_update("u.zip", buf.getvalue())

    async def test_broken_update_is_rejected(self):
        self.assertIn("agent.py", await a.validate_update({"agent.py": b"def ("}))
        self.assertIsNotNone(await a.validate_update({"agent.py": b"import nope_module"}))

    async def test_docker_preflight_builds_runs_and_smoke_tests_candidate(self):
        calls = []
        async def fake_run(*args, **kwargs):
            calls.append(args)
            if args[:3] == ("docker", "image", "inspect"):
                return 1, "not found"
            if args[:2] == ("docker", "run"):
                return 0, "container-id"
            if args[:3] == ("docker", "inspect", "-f"):
                return 0, "true"
            return 0, "ok"
        original_run, original_sleep = updater._run_process, updater.asyncio.sleep
        async def no_sleep(_seconds):
            return None
        updater._run_process, updater.asyncio.sleep = fake_run, no_sleep
        try:
            with tempfile.TemporaryDirectory() as tmp:
                Path(tmp, "Dockerfile.sandbox").write_text('FROM python:3.12-slim\nCMD ["sleep", "infinity"]\n')
                self.assertIsNone(await updater.validate_docker_candidate(Path(tmp)))
        finally:
            updater._run_process, updater.asyncio.sleep = original_run, original_sleep
        self.assertTrue(any(c[:2] == ("docker", "build") for c in calls))
        self.assertTrue(any(c[:2] == ("docker", "exec") for c in calls))
        smoke = next(c for c in calls if c[:2] == ("docker", "exec"))
        self.assertIn("numpy", smoke[-1])

    async def test_revoked_user_task_is_dropped(self):
        agent, _ = make()
        telegram_ui.agent = agent
        agent.store.add_task(999, "once", "x", "p", 1.0)
        self.assertEqual(await a.dispatch_due(None, now=10.0), [])
        self.assertEqual(agent.store.list_tasks(999), [])

    async def test_delivery_failure_retries_only_saved_result(self):
        agent, _ = make()
        telegram_ui.agent = agent
        tid = agent.store.add_task(1, "once", "", "create report", time.time() - 1)
        model_calls = 0
        send_calls = 0

        async def run_scheduled(bot, task_id, owner, prompt):
            nonlocal model_calls
            model_calls += 1
            return "generated once"

        async def send(bot, owner, text):
            nonlocal send_calls
            send_calls += 1
            if send_calls == 1:
                raise RuntimeError("Telegram temporarily unavailable")

        original_run, original_send = agent.run_scheduled, telegram_ui.send_reply
        agent.run_scheduled, telegram_ui.send_reply = run_scheduled, send
        try:
            await a.dispatch_due(None)
            await asyncio.gather(*list(a.BG_TASKS))
            self.assertEqual(model_calls, 1)
            self.assertEqual(agent.store.task_status(tid, 1)[0], "delivery_pending")
            await a.dispatch_due(None, now=time.time() + 130)
            await asyncio.gather(*list(a.BG_TASKS))
            self.assertEqual(model_calls, 1)
            self.assertEqual(send_calls, 2)
            self.assertEqual(agent.store.list_tasks(1), [])
        finally:
            agent.run_scheduled, telegram_ui.send_reply = original_run, original_send

    async def test_recurring_task_is_claimed_before_next_time_moves(self):
        agent, _ = make()
        telegram_ui.agent = agent
        now = time.time()
        tid = agent.store.add_task(1, "interval", "5", "send report", now - 1)
        original_run, original_send = agent.run_scheduled, telegram_ui.send_reply
        async def run_scheduled(bot, task_id, owner, prompt):
            return "done"
        async def send(bot, owner, text):
            return None
        agent.run_scheduled, telegram_ui.send_reply = run_scheduled, send
        try:
            self.assertEqual(await a.dispatch_due(None, now=now), [tid])
            await asyncio.gather(*list(a.BG_TASKS))
            row = agent.store.list_tasks(1)[0]
            self.assertEqual(row[0], tid)
            self.assertGreater(row[4], now)
            self.assertEqual(agent.store.task_status(tid, 1)[0], "pending")
        finally:
            agent.run_scheduled, telegram_ui.send_reply = original_run, original_send

    async def test_command_output_is_capped(self):
        real = asyncio.create_subprocess_exec

        async def fake(_docker, *args, **kw):
            return await real(sys.executable, "-c", "print('x'*5_000_000)", **kw)
        asyncio.create_subprocess_exec = fake
        try:
            rc, out = await a.Sandbox()._docker("ps")
        finally:
            asyncio.create_subprocess_exec = real
        self.assertEqual(rc, 0)
        self.assertLess(len(out), a.MAX_EXEC_BYTES + 100)

    def test_reply_formatting(self):
        self.assertEqual(a.markdown_to_html("**a** `<b>`"), "<b>a</b> <code>&lt;b&gt;</code>")
        parts = a.split_reply("```py\n" + "x = 1\n" * 1500 + "```")
        self.assertTrue(all(p.count("```") % 2 == 0 for p in parts))


class SandboxAndUpdateTests(unittest.IsolatedAsyncioTestCase):
    def fake(self, state="ok"):
        box, calls = a.Sandbox(), []

        async def docker(*args, **kwargs):
            calls.append(args)
            if state == "down":
                return 1, "Cannot connect to the Docker daemon"
            if args[:2] == ("image", "inspect"):
                return 0, "old-label" if "Labels" in args[3] else "sha256:1"
            if args[0] == "inspect":
                return 1, ""
            return 0, ""
        box._docker = docker
        return box, calls

    async def test_stale_image_is_used_until_background_rebuild(self):
        box, calls = self.fake()
        await box.ensure_image()
        self.assertFalse([c for c in calls if c[0] == "build"])
        await box.ensure_image(rebuild=True)
        self.assertTrue([c for c in calls if c[0] == "build"])

    async def test_shared_access_and_hardening(self):
        for owner, mode, skills_ro in ((1, "rw", False), (999, "ro", True), (None, "rw", True)):
            box, calls = self.fake()
            await box.ensure_container(owner)
            args = [c for c in calls if c[0] == "run"][0]
            self.assertIn(f"{a.SHARED}:/shared:{mode}", args)
            self.assertEqual(f"{a.SHARED_SKILLS}:/shared/skills:ro" in args, skills_ro)
            self.assertIn("--read-only", args)

    async def test_code_update_does_not_need_docker(self):
        same = (a.BASE / "Dockerfile.sandbox").read_bytes()
        self.assertFalse(a.image_changed({"agent.py": b""}))
        crlf = same.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        self.assertFalse(a.image_changed({"Dockerfile.sandbox": crlf}))
        self.assertTrue(a.image_changed({"Dockerfile.sandbox": same + b"RUN true\n"}))


if __name__ == "__main__":
    unittest.main()
