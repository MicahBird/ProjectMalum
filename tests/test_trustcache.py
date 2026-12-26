"""Merging static trust caches (malum-xlate/trustcache.py)."""

import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "malum-xlate"))

import trustcache  # noqa: E402


def module(version, uuid, *entries):
    return struct.pack("<I16sI", version, uuid, len(entries)) + b"".join(entries)


def v2(name, category=0):
    return name * 20 + bytes([2, 0, category, 0])


class Merge(unittest.TestCase):
    def test_sorted_union_in_one_version_2_module(self):
        first = module(2, b"A" * 16, v2(b"c"), v2(b"a", category=5))
        second = module(1, b"B" * 16, b"b" * 20 + bytes([2, 1]), b"a" * 20 + bytes([1, 0]))
        merged = trustcache.merge([first, second], added=[b"d" * 20])
        self.assertEqual(merged, module(2, b"A" * 16, v2(b"a"), b"b" * 20 + bytes([2, 1, 0, 0]), v2(b"c"), v2(b"d")))

    def test_malformed_input_is_refused(self):
        whole = module(2, b"A" * 16, v2(b"a"))
        for bad in (b"", module(3, b"A" * 16), whole[:-1], whole + b"\0"):
            with self.assertRaises(ValueError):
                trustcache.merge([bad])
        with self.assertRaises(ValueError):
            trustcache.merge([whole], added=[b"short"])


if __name__ == "__main__":
    unittest.main()
