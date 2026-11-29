import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from progress import Tracker, parse_frame  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MIB = 1024**2


def replay(name, chunk=97):
    """Feed a captured terminal session in awkward chunk sizes, like a real pty read."""
    data = (FIXTURES / name).read_bytes().decode("utf-8")
    t = Tracker()
    log = "".join(t.feed(data[i:i + chunk]) for i in range(0, len(data), chunk))
    return t, log


class ParseFrameTests(unittest.TestCase):
    def test_counts_and_files(self):
        counts, files = parse_frame("\x1b[1A\x1b[2K\rℹ Uploaded 2 | Skipped 1 | Queued 3\r\n"
                                    "⠋ 26.67% my file (1).bin (15.00 MiB)\r\n⠙ 0.00% s.txt (6 B)\r\n")
        self.assertEqual(counts, {"Uploaded": 2, "Skipped": 1, "Queued": 3})
        self.assertEqual(files, [("my file (1).bin", 26.67, 15 * MIB), ("s.txt", 0.0, 6)])


class TrackerTests(unittest.TestCase):
    def test_all_new_upload(self):
        t, log = replay("upload_all_new.tty")
        t.set_totals(45 * MIB + 6, 4)
        snap = t.snapshot()
        self.assertEqual(snap["files_done"], 4)
        self.assertEqual(snap["done_bytes"], 45 * MIB + 6)
        # The three big files were seen transferring; the 6-byte one went too fast to show.
        self.assertEqual(t.sent_bytes, 45 * MIB)
        self.assertEqual(snap["counts"].get("Uploaded"), 5)
        self.assertEqual(snap["active"], [])
        # The redraws stay out of the log; the summary goes in.
        self.assertIn("Transfer summary:", log)
        self.assertIn("Uploaded: 6 items (45.00 MiB)", log)
        self.assertNotIn("Queued", log)
        self.assertNotIn("\x1b", log)

    def test_skipped_files_are_done_but_not_sent(self):
        t, log = replay("upload_one_changed.tty")
        self.assertEqual(t.files_done, 4)
        self.assertEqual(t.done_bytes, 45 * MIB + 6)
        self.assertEqual(t.sent_bytes, 15 * MIB)  # only f2.bin was uploaded
        self.assertIn("Skipped: 3 items", log)

    def test_percent_while_running_and_when_finished(self):
        data = (FIXTURES / "upload_one_changed.tty").read_text()
        cut = data.index("53.34% f2.bin")
        t = Tracker()
        t.feed(data[:data.index("\x1b[?25h", cut) + 6])
        t.set_totals(45 * MIB + 6, 4)
        snap = t.snapshot()
        # 3 skipped files (30 MiB + 6 B) done, f2.bin about half sent.
        self.assertAlmostEqual(snap["done_bytes"], 30 * MIB + 6 + 0.5334 * 15 * MIB, delta=1024)
        self.assertTrue(55 < snap["percent"] < 90, snap["percent"])
        self.assertEqual(snap["active"][0]["name"], "f2.bin")
        t.feed(data[data.index("\x1b[?25h", cut) + 6:])
        t.finish()
        self.assertEqual(t.snapshot()["percent"], 100.0)

    def test_unknown_total_while_scanning(self):
        t, _ = replay("upload_all_new.tty")
        snap = t.snapshot()
        self.assertTrue(snap["scanning"])
        self.assertIsNone(snap["percent"])

    def test_terminal_shows_output_then_live_block(self):
        data = (FIXTURES / "upload_one_changed.tty").read_text()
        cut = data.index("\x1b[?25h", data.index("53.34% f2.bin")) + 6
        t = Tracker()
        t.note("$ proton-drive fs upload ...")
        t.feed(data[:cut])
        screen = t.snapshot()["terminal"].splitlines()
        self.assertEqual(screen[0], "$ proton-drive fs upload ...")
        self.assertRegex(screen[1], r"^ℹ Uploaded \d+ \| Skipped \d+ \| Queued \d+$")
        self.assertRegex(screen[2], r"^\S 53\.34% f2\.bin \(15\.00 MiB\)$")  # spinner kept
        self.assertNotIn("\x1b", "\n".join(screen))
        # When it ends, the live block goes and the summary stays, as on a real terminal.
        t.feed(data[cut:])
        t.finish()
        screen = t.snapshot()["terminal"]
        self.assertIn("Transfer summary:", screen)
        self.assertNotIn("Queued", screen)

    def test_plain_text_passes_through(self):
        t = Tracker()
        self.assertEqual(t.feed("Node not found: x\r\n"), "Node not found: x\n")


if __name__ == "__main__":
    unittest.main()
