import tempfile
import unittest
from pathlib import Path

from storage import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "data" / "agent.db", legacy_owner=10)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def test_chat_round_trip(self):
        history = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]
        self.store.save_chat(123, "summary", history)
        summary, restored = self.store.load_chat(123)
        self.assertEqual(summary, "summary")
        self.assertEqual(restored, history)

    def test_memories_are_scoped_by_owner(self):
        self.store.add_memory("private A", None, 123)
        self.store.add_memory("private B", None, 456)
        self.assertEqual([x[0] for x in self.store.all_memories(123)], ["private A"])
        self.assertEqual([x[0] for x in self.store.all_memories(456)], ["private B"])

    def test_tasks_are_scoped_and_can_be_deleted(self):
        first = self.store.add_task(123, "once", "spec", "do A", 100.0)
        second = self.store.add_task(456, "once", "spec", "do B", 200.0)
        self.assertEqual(len(self.store.list_tasks(123)), 1)
        self.assertFalse(self.store.delete_task(second, 123))
        self.assertTrue(self.store.delete_task(first, 123))
        self.assertEqual(len(self.store.list_tasks(456)), 1)

    def test_one_time_task_is_claimed_only_once_and_can_be_requeued(self):
        task = self.store.add_task(123, "once", "spec", "do once", 10.0)
        self.assertEqual(len(self.store.due_tasks(10.0)), 1)
        self.assertTrue(self.store.claim_task(task, 10.0))
        self.assertFalse(self.store.claim_task(task, 10.0))
        self.assertEqual(self.store.due_tasks(10.0), [])
        self.store.requeue_task(task, 20.0)
        self.assertEqual(len(self.store.due_tasks(20.0)), 1)
        self.assertTrue(self.store.claim_task(task, 20.0))
        self.assertTrue(self.store.delete_task(task, 123))

    def test_settings_round_trip(self):
        self.store.set_setting(123, "mode", "")
        self.assertEqual(self.store.get_setting(123, "mode"), "")
        self.assertIsNone(self.store.get_setting(456, "mode"))


if __name__ == "__main__":
    unittest.main()
