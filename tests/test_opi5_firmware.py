"""The Orange Pi 5 boot chain: pinned inputs, the 115200 settings and the serial probe."""
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "malum-xlate"))
import build_opi5_firmware as firmware  # noqa: E402


class BaudSettings(unittest.TestCase):
    PARAMS = "uart id=\nuart iomux=\nuart baudrate=\n\nsr_idle=\n"

    def test_ddr_parameter_is_filled_in(self):
        self.assertEqual(firmware.set_ddr_baud(self.PARAMS), self.PARAMS.replace("rate=", "rate=115200"))

    def test_ddr_parameter_must_be_there_once_and_empty(self):
        for params in ("uart id=\n", self.PARAMS * 2, "uart baudrate=1500000\n"):
            with self.subTest(params=params), self.assertRaises(ValueError):
                firmware.set_ddr_baud(params)

    def test_ddr_blob_readback(self):
        firmware.check_ddr_baud("uart id=2\nuart baudrate=115200\n")
        for readback in ("uart baudrate=1500000\n", "uart id=2\n"):
            with self.subTest(readback=readback), self.assertRaises(ValueError):
                firmware.check_ddr_baud(readback)

    def test_uboot_and_tfa_use_the_same_rate(self):
        config = (firmware.PLATFORM / "uboot.config").read_text().splitlines()
        self.assertIn(f"CONFIG_BAUDRATE={firmware.BAUD}", config)
        patch = (firmware.PLATFORM / "tf-a-console.patch").read_text()
        self.assertIn(f"+#define RK_DBG_UART_BAUDRATE\t\t{firmware.BAUD}\n", patch)


class PinnedInputs(unittest.TestCase):
    def test_other_bytes_are_refused_before_anything_is_written(self):
        with TemporaryDirectory() as temp:
            other = Path(temp) / "other.tar.gz"
            other.write_bytes(b"not the archive")
            output = Path(temp) / "out"
            with self.assertRaisesRegex(ValueError, "not the pinned file"):
                firmware.build(other, other, other, Path(temp), output, 1)
            self.assertFalse(output.exists())


@unittest.skipUnless(all(map(shutil.which, ("aarch64-linux-gnu-gcc", "aarch64-linux-gnu-objcopy",
                                            "qemu-system-aarch64"))),
                     "needs aarch64-linux-gnu-gcc and qemu-system-aarch64")
class Probe(unittest.TestCase):
    def test_prints_its_report_at_el2(self):
        # raspi3b's mini UART has the DW 8250's THR and LSR layout at 0x3f215040.
        with TemporaryDirectory() as temp:
            elf, image = Path(temp) / "probe.elf", Path(temp) / "probe.img"
            subprocess.run(["aarch64-linux-gnu-gcc", "-nostdlib", "-static", "-Wl,--build-id=none", "-Wl,-Ttext=0",
                            "-DUART2=0x3f215040", "-DGICD=0x100000", "-o", elf, firmware.PLATFORM / "probe.S"],
                           check=True)
            subprocess.run(["aarch64-linux-gnu-objcopy", "-O", "binary", "-j", ".text", elf, image], check=True)
            self.assertEqual(image.read_bytes()[0x38:0x3c], b"ARM\x64")
            try:  # The probe ends in a wfe loop, so QEMU runs until the timeout.
                subprocess.run(["qemu-system-aarch64", "-M", "raspi3b", "-kernel", image, "-display", "none",
                                "-monitor", "none", "-serial", "null", "-serial", "stdio"],
                               capture_output=True, timeout=5)
                self.fail("QEMU exited")
            except subprocess.TimeoutExpired as done:
                output = done.stdout.decode()
        self.assertIn("CurrentEL     0x0000000000000008", output)
        self.assertIn("[opi5-probe] done", output)


if __name__ == "__main__":
    unittest.main()
