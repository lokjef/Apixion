import tempfile
import unittest
from pathlib import Path

from storage import Store


class ScheduledTaskReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "agent.db", legacy_owner=1)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_model_execution_is_limited_to_three_attempts(self):
        tid = self.store.add_task(1, "once", "", "run a command", 100.0)
        now = 100.0
        for attempt in range(1, 4):
            claimed = self.store.claim_task(tid, now)
            self.assertEqual(claimed[0], "run")
            self.assertEqual(claimed[8], attempt)  # attempts column in claimed record
            state = self.store.retry_task(tid, "model unavailable", now, max_attempts=3)
            if attempt < 3:
                self.assertEqual(state, "pending")
                now += 121 if attempt == 1 else 601
            else:
                self.assertEqual(state, "failed")
        self.assertEqual(self.store.task_status(tid, 1)[0], "failed")
        self.assertEqual(self.store.due_tasks(now + 1000), [])

    def test_delivery_retry_does_not_reenter_model_state(self):
        tid = self.store.add_task(1, "once", "", "make a report", 100.0)
        run_claim = self.store.claim_task(tid, 100.0)
        self.assertEqual(run_claim[0], "run")
        self.assertTrue(self.store.save_task_result(tid, "already generated report"))

        first_delivery = self.store.claim_task(tid, 101.0)
        self.assertEqual(first_delivery[0], "deliver")
        self.assertEqual(first_delivery[9], "already generated report")
        self.assertEqual(self.store.retry_delivery(tid, "Telegram unavailable", 101.0), "delivery_pending")

        retry = self.store.claim_task(tid, 222.0)
        self.assertEqual(retry[0], "deliver")
        self.assertEqual(retry[9], "already generated report")
        self.assertTrue(self.store.complete_task(tid, 223.0))
        self.assertEqual(self.store.list_tasks(1), [])

    def test_interrupted_model_run_is_not_replayed_but_delivery_is_recovered(self):
        run_id = self.store.add_task(1, "once", "", "run", 1.0)
        delivery_id = self.store.add_task(1, "once", "", "deliver", 1.0)
        self.store.claim_task(run_id, 2.0)
        self.store.claim_task(delivery_id, 2.0)
        self.store.save_task_result(delivery_id, "stored result")
        self.store.claim_task(delivery_id, 3.0)

        self.store.recover_interrupted_tasks()
        self.assertEqual(self.store.task_status(run_id, 1)[0], "failed")
        self.assertEqual(self.store.task_status(delivery_id, 1)[0], "delivery_pending")

    def test_recurring_task_survives_failures_and_restart(self):
        tid = self.store.add_task(1, "cron", "0 9 * * *", "news", 100.0)
        now = 100.0
        for expected in ("pending", "pending", "skipped"):
            self.assertEqual(self.store.claim_task(tid, now)[0], "run")
            self.assertEqual(self.store.retry_task(tid, "off", now), expected)
            now += 700
        self.assertEqual(self.store.task_status(tid, 1)[:2], ("pending", 0))
        self.store.claim_task(tid, now)
        self.store.recover_interrupted_tasks()
        self.assertEqual(self.store.task_status(tid, 1)[0], "pending")

    def test_recurring_delivery_failure_does_not_disable_task(self):
        tid = self.store.add_task(1, "interval", "60", "p", 1.0)
        self.store.claim_task(tid, 2.0)
        self.store.save_task_result(tid, "r")
        now = 3.0
        for expected in ("delivery_pending", "delivery_pending", "skipped"):
            self.assertEqual(self.store.claim_task(tid, now)[0], "deliver")
            self.assertEqual(self.store.retry_delivery(tid, "off", now), expected)
            now += 700
        self.assertEqual(self.store.task_status(tid, 1)[0], "pending")


if __name__ == "__main__":
    unittest.main()
