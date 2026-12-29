import unittest
from scheduler import compute_next


class SchedulerModuleTests(unittest.TestCase):
    def test_interval_next_run_uses_minutes(self):
        self.assertEqual(compute_next("interval", "5", 1000.0), 1300.0)

    def test_interval_next_run_is_deterministic(self):
        now = 1_800_000_000.0
        self.assertEqual(compute_next("interval", "15", now), now + 900.0)


if __name__ == "__main__":
    unittest.main()
