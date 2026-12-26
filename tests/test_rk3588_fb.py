#!/usr/bin/env python3
"""The Orange Pi 5's framebuffer handoff from U-Boot's device tree."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "malum-xlate"))

import board_rk3588 as rk  # noqa: E402


class Framebuffer(unittest.TestCase):
    def test_only_the_board_takes_the_firmware_screen(self):
        self.assertTrue(rk.RK3588.firmware_framebuffer)
        self.assertFalse(rk.QEMU_VIRT.firmware_framebuffer)

    def test_device_tree_reader(self):
        cc = shutil.which("clang") or shutil.which("gcc")
        if not cc:
            self.skipTest("no C compiler")
        with tempfile.TemporaryDirectory() as temp:
            exe = Path(temp) / "fb"
            subprocess.run([cc, "-std=c11", "-Wall", "-Wextra", "-Werror", "-fsanitize=address,undefined",
                            str(ROOT / "tests/rk3588_fb_driver.c"), "-o", str(exe)], check=True)
            subprocess.run([str(exe)], check=True)


if __name__ == "__main__":
    unittest.main()
