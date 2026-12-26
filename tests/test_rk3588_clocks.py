#!/usr/bin/env python3
"""The Orange Pi 5's CPU clock setup, against a fake register file."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "malum-xlate"))

import board_rk3588 as rk  # noqa: E402


class Clocks(unittest.TestCase):
    def test_only_the_board_touches_the_clock_unit(self):
        self.assertTrue(rk.RK3588.raise_cpu_clocks)
        self.assertFalse(rk.QEMU_VIRT.raise_cpu_clocks)

    def test_register_writes(self):
        cc = shutil.which("clang") or shutil.which("gcc")
        if not cc:
            self.skipTest("no C compiler")
        with tempfile.TemporaryDirectory() as temp:
            exe = Path(temp) / "clocks"
            subprocess.run([cc, "-std=c11", "-Wall", "-Wextra", "-Werror",
                            str(ROOT / "tests/rk3588_clocks_driver.c"), "-o", str(exe)], check=True)
            subprocess.run([str(exe)], check=True)


if __name__ == "__main__":
    unittest.main()
