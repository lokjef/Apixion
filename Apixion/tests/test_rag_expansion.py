import os
import sys
import tempfile
import unittest
from pathlib import Path

TMP = tempfile.mkdtemp()
os.environ.update(WORKSPACE=TMP + "/ws", DATA_DIR=TMP + "/data", ALLOWED_USER_IDS="1", TOOL_MODE="native")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config  # noqa: E402
import rag  # noqa: E402
from storage import Store  # noqa: E402


class TinyEmbedder:
    async def embed(self, texts):
        words = ("польз", "зову", "леони", "лёня", "кот")
        return [config.normalize([float(w in rag.tokens(t)) for w in words] + [0.05]) for t in texts]


class PinnedMemoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "agent.db", 1)
        self.rag = rag.Rag(self.store, TinyEmbedder())

    async def asyncTearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    async def test_pinned_fact_is_listed_and_not_duplicated_in_recall(self):
        await self.rag.save_memory(1, "Пользователя зовут Леонид, он же Лёня", pinned=True)
        rid = self.rag.memories(1)[0][0]
        self.assertEqual(self.rag.pinned(1)[0][0], rid)
        self.assertEqual(self.rag.pinned(2), [])
        self.assertEqual(await self.rag.recall(1, "как зовут пользователя"), "")
        self.assertFalse(self.rag.set_pinned(2, rid, False))
        self.assertTrue(self.rag.set_pinned(1, rid, False))
        self.assertIn("Леонид", await self.rag.recall(1, "как зовут пользователя"))

    def test_followup_question_uses_previous_subject(self):
        resolved = rag.resolve_followup("а сколько он стоит?", "Расскажи о MacBook Pro M4")
        self.assertIn("MacBook Pro M4", resolved)
        self.assertLess(len(rag.resolve_followup("а где это?", "x" * 3000)), 320)


if __name__ == "__main__":
    unittest.main()
