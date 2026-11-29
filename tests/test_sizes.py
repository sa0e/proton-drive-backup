import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import sizes  # noqa: E402


class MeasureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name) / "src"
        (root / "a" / "b").mkdir(parents=True)
        (root / "one.txt").write_bytes(b"x" * 100)
        (root / "a" / "two.bin").write_bytes(os.urandom(5000))
        (root / "a" / "b" / "three").write_bytes(b"")
        (Path(self.tmp.name) / "outside.bin").write_bytes(b"y" * 9999)
        os.symlink(Path(self.tmp.name) / "outside.bin", root / "link")     # not followed
        os.symlink(Path(self.tmp.name), root / "a" / "loop")              # no endless loop
        self.root = str(root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tree(self):
        t = sizes.measure(self.root)
        self.assertEqual(t["bytes"], 5100)
        self.assertEqual(t["files"], 3)
        self.assertEqual(t["folders"], 3)
        self.assertEqual(t["errors"], 0)
        self.assertGreater(t["disk"], 0)

    def test_single_file_and_missing(self):
        self.assertEqual(sizes.measure(self.root + "/one.txt")["bytes"], 100)
        self.assertTrue(sizes.measure(self.root + "/nope").get("missing"))

    def test_cache_measures_in_background(self):
        cache = sizes.SizeCache(Path(self.tmp.name) / "sizes.json")
        cache.request([self.root])
        for _ in range(100):
            e = cache.get(self.root)
            if "bytes" in e and not e.get("measuring"):
                break
            time.sleep(0.02)
        self.assertEqual(e["bytes"], 5100)
        # Survives a restart; a fresh entry isn't re-measured unless forced.
        cache2 = sizes.SizeCache(Path(self.tmp.name) / "sizes.json")
        self.assertEqual(cache2.get(self.root)["files"], 3)
        cache2.request([self.root])
        self.assertFalse(cache2.get(self.root).get("measuring"))
        cache2.forget_except(set())
        self.assertEqual(cache2.get(self.root), {})


if __name__ == "__main__":
    unittest.main()
