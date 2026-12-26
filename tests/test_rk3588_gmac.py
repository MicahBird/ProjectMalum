#!/usr/bin/env python3
"""The Orange Pi 5 Ethernet driver's register decisions and what it shares with the packer."""

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "malum-xlate"))

import board_rk3588 as rk  # noqa: E402
from board_bcm2712 import PHYS_BASE  # noqa: E402


class Gmac(unittest.TestCase):
    def test_register_decisions(self):
        cxx = shutil.which("clang++") or shutil.which("g++")
        if not cxx:
            self.skipTest("no C++ compiler")
        with tempfile.TemporaryDirectory() as temp:
            exe = Path(temp) / "gmac"
            subprocess.run([cxx, "-std=c++20", "-Wall", "-Wextra", "-Werror",
                            str(ROOT / "tests/rk3588_gmac_driver.cpp"), "-o", str(exe)], check=True)
            subprocess.run([str(exe)], check=True)

    def test_the_driver_and_the_packer_agree_on_the_memory_layout(self):
        source = (ROOT / "malum-kext/eth_rk3588_gmac.cpp").read_text()
        constant = {name: int(value, 16) for name, value in
                    re.findall(r"constexpr uint64_t (kFdtHandoff|kRamEnd) = (0x[0-9a-f]+)ULL;", source)}
        self.assertEqual(constant["kFdtHandoff"], rk.FDT_HANDOFF_PA)
        self.assertEqual(constant["kRamEnd"], PHYS_BASE + rk.RK3588.mem_size)
        self.assertLess(rk.FDT_HANDOFF_PA, PHYS_BASE)


if __name__ == "__main__":
    unittest.main()
