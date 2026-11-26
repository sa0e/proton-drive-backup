import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from cron import Cron, CronError, validate  # noqa: E402


def nxt(expr, after):
    return Cron.parse(expr).next_after(datetime.fromisoformat(after)).isoformat(timespec="minutes")


class CronTests(unittest.TestCase):
    def test_daily(self):
        self.assertEqual(nxt("0 3 * * *", "2026-11-25T02:59"), "2026-11-25T03:00")
        self.assertEqual(nxt("0 3 * * *", "2026-11-25T03:00"), "2026-11-26T03:00")

    def test_strictly_after_drops_seconds(self):
        self.assertEqual(nxt("* * * * *", "2026-11-25T10:00:30"), "2026-11-25T10:01")

    def test_steps_and_ranges(self):
        self.assertEqual(nxt("*/15 * * * *", "2026-11-25T10:01"), "2026-11-25T10:15")
        self.assertEqual(nxt("0 */6 * * *", "2026-11-25T13:00"), "2026-11-25T18:00")
        self.assertEqual(nxt("30 9-17/4 * * *", "2026-11-25T14:00"), "2026-11-25T17:30")
        self.assertEqual(nxt("5,10 * * * *", "2026-11-25T10:06"), "2026-11-25T10:10")

    def test_weekday(self):  # 2026-11-25 is a Wednesday
        self.assertEqual(nxt("0 3 * * 0", "2026-11-25T00:00"), "2026-11-29T03:00")
        self.assertEqual(nxt("0 3 * * 7", "2026-11-25T00:00"), "2026-11-29T03:00")
        self.assertEqual(nxt("0 9 * * 1-5", "2026-11-27T10:00"), "2026-11-30T09:00")

    def test_dom_or_dow(self):
        # 1st of the month OR any Friday
        self.assertEqual(nxt("0 0 1 * 5", "2026-11-25T00:00"), "2026-11-27T00:00")
        self.assertEqual(nxt("0 0 1 * 5", "2026-11-28T00:00"), "2026-12-01T00:00")

    def test_month_rollover_and_leap_day(self):
        self.assertEqual(nxt("0 0 1 * *", "2026-12-15T00:00"), "2027-01-01T00:00")
        self.assertEqual(nxt("0 0 29 2 *", "2026-03-01T00:00"), "2028-02-29T00:00")

    def test_aliases(self):
        self.assertEqual(nxt("@hourly", "2026-11-25T10:30"), "2026-11-25T11:00")
        self.assertEqual(nxt("@daily", "2026-11-25T10:30"), "2026-11-26T00:00")

    def test_invalid(self):
        for bad in ["", "* * * *", "60 * * * *", "* 24 * * *", "*/0 * * * *", "a * * * *",
                    "5-1 * * * *", "* * 0 * *", "1,,2 * * * *"]:
            with self.subTest(bad=bad):
                self.assertIsNotNone(validate(bad))
                with self.assertRaises(CronError):
                    Cron.parse(bad)
        self.assertIsNone(validate("0 3 * * *"))


if __name__ == "__main__":
    unittest.main()
