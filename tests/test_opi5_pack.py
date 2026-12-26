"""The Orange Pi 5 kernel image: serial patches, DeviceTree edits and layout (malum-xlate/pack_opi5.py)."""
import shutil
import struct
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "malum-xlate"))
sys.path.insert(0, str(ROOT / "tests"))
import appledt  # noqa: E402
import board_rk3588 as rk  # noqa: E402
import pack_opi5  # noqa: E402
from test_appledt_nvram import node, prop  # noqa: E402

CC, OBJCOPY = "aarch64-linux-gnu-gcc", "aarch64-linux-gnu-objcopy"
VB = 0xfffffe0009ed0000  # at or below every patched address
PATCHES = rk.SERIAL_PATCHES + rk.AFF1_PATCHES


def kernel_code() -> bytearray:
    kc = bytearray(max(va for va, _, _ in PATCHES) - VB + 0x100)
    for va, orig, _ in PATCHES:
        struct.pack_into(f"<{len(orig)}I", kc, va - VB, *orig)
    return kc


class KernelPatches(unittest.TestCase):
    def test_patches_replace_only_their_words(self):
        for board, patches in ((rk.RK3588, PATCHES), (rk.QEMU_VIRT, ())):
            kc = kernel_code()
            expected = bytearray(kc)
            for va, _, new in patches:
                struct.pack_into(f"<{len(new)}I", expected, va - VB, *new)
            rk.patch_kernel(kc, VB, board)
            self.assertEqual(kc, expected)

    def test_a_different_kernel_is_left_untouched(self):
        for va, _, _ in PATCHES:
            kc = kernel_code()
            kc[va - VB] ^= 1
            before = bytes(kc)
            with self.subTest(va=hex(va)), self.assertRaises(ValueError):
                rk.patch_kernel(kc, VB, rk.RK3588)
            self.assertEqual(bytes(kc), before)

    @unittest.skipUnless(shutil.which(CC) and shutil.which(OBJCOPY), f"needs {CC} and {OBJCOPY}")
    def test_replacement_words_are_the_intended_instructions(self):
        source = ("ret\n"
                  "ldr w8, [x8, #0x14]\nubfx w0, w8, #5, #1\nnop\n"  # 8250 LSR.THRE
                  "ldr w8, [x8, #0x14]\nand w0, w8, #1\nnop\n"  # 8250 LSR.DR
                  "and x0, x15, #0xffff\n")  # MPIDR Aff1:Aff0
        with TemporaryDirectory() as temp:
            obj, raw = Path(temp) / "a.o", Path(temp) / "a.bin"
            subprocess.run([CC, "-c", "-x", "assembler", "-", "-o", str(obj)], input=source, text=True, check=True)
            subprocess.run([OBJCOPY, "-O", "binary", "-j", ".text", str(obj), str(raw)], check=True)
            code = raw.read_bytes()
        words = [word for _, _, new in PATCHES for word in new]
        self.assertEqual(list(struct.unpack(f"<{len(code) // 4}I", code)), words)


def template() -> appledt.DeviceTree:
    def named(name, *props, kids=()):
        return node([prop("name", name.encode() + b"\0"), *props], list(kids))

    reg = prop("reg", bytes(16))
    arm_io = named("arm-io", prop("ranges", bytes(24)), kids=[
        named(n, reg) for n in ("uart0", "gic", "pl031-rtc", "gfx", "pvpanic")])
    cpus = named("cpus", kids=[named(f"cpu{i}", prop("state", b"waiting\0")) for i in range(10)])
    return appledt.DeviceTree(named("device-tree", prop("clock-frequency", bytes(4)), kids=[
        arm_io, cpus, named("product", prop("product-name", b"x\0"), prop("product-description", b"x\0")),
        named("chosen", kids=[named("memory-map")]), named("memory", reg), named("port-virtual-1")]))


class DeviceTreeEdits(unittest.TestCase):
    def physical(self, dt, path):
        """Translate a node's reg windows through /arm-io ranges, as XNU does."""
        ranges = list(struct.iter_unpack("<QQQ", dt.get("/device-tree/arm-io", "ranges")))
        windows = []
        for child, size in struct.iter_unpack("<QQ", dt.get(path, "reg")):
            matches = [parent + child - base for base, parent, length in ranges if base <= child < base + length]
            self.assertEqual(len(matches), 1, f"{path}: {child:#x} is in {len(matches)} ranges")
            windows.append((matches[0], size))
        return windows

    def test_registers_and_first_range(self):
        for board in (rk.RK3588, rk.QEMU_VIRT):
            dt = template()
            rk.describe_machine(dt, board)
            with self.subTest(uart=hex(board.uart_pa)):
                # A SoC base of 0 stops XNU before its console exists.
                first = struct.unpack_from("<QQQ", dt.get("/device-tree/arm-io", "ranges"))
                self.assertEqual(first, (0, board.mmio_pa, board.mmio_size))
                self.assertEqual(self.physical(dt, "/device-tree/arm-io/uart0"), [(board.uart_pa, 0x1000)])
                self.assertEqual([pa for pa, _ in self.physical(dt, "/device-tree/arm-io/gic")],
                                 [board.gicd_pa, board.gicr_pa, board.its_pa])
                self.assertEqual(self.physical(dt, "/device-tree/arm-io/pl031-rtc"), [(board.rtc_pa, 0x1000)])

    def test_cores_carry_their_real_affinity_and_no_virtual_devices(self):
        dt = template()
        rk.describe_machine(dt, rk.RK3588)
        cpus = [f"/device-tree/cpus/cpu{i}" for i in range(8)]
        self.assertEqual(dt.children["/device-tree/cpus"], cpus)
        for i, cpu in enumerate(cpus):
            self.assertEqual(dt.get(cpu, "reg"), struct.pack("<I", i << 8))
            self.assertEqual(dt.get(cpu, "cpu-id"), struct.pack("<I", i))
            self.assertEqual(dt.get(cpu, "state"), b"running\0" if i == 0 else b"waiting\0")
        for gone in ("/device-tree/arm-io/gfx", "/device-tree/arm-io/pvpanic", "/device-tree/port-virtual-1"):
            self.assertNotIn(gone, dt.nodes)


class RootFromDisk(unittest.TestCase):
    def built(self, root_system):
        blob = pack_opi5.build_device_tree(template().serialize(), rk.RK3588, 0x100, root_system=root_system)
        return appledt.DeviceTree(blob)

    def test_the_system_volume_is_matched_only_when_asked(self):
        chosen = "/device-tree/chosen"
        self.assertEqual(self.built(True).get(chosen, "root-matching"), pack_opi5.ROOT_MATCH_SYSTEM)
        self.assertNotIn("root-matching", self.built(False).nodes[chosen])

    def test_the_kext_gets_the_nvram_bank_macos_gets(self):
        dt, chosen = self.built(False), "/device-tree/chosen"
        self.assertEqual(dt.get(chosen, "malum-nvram-bank"), dt.get(chosen, "nvram-proxy-data"))
        self.assertEqual(len(dt.get(chosen, "malum-nvram-bank")), 0x4000)

    def test_a_disk_and_a_ramdisk_root_exclude_each_other(self):
        with self.assertRaisesRegex(ValueError, "either the ramdisk or the installed system"):
            pack_opi5.pack(b"", b"", b"", b"", rk.RK3588, "", ramdisk=b"x", root_system=True)


class Layout(unittest.TestCase):
    def test_parts_land_at_their_addresses_behind_an_image_header(self):
        image = pack_opi5.layout({pack_opi5.EL2_PA: b"stub", pack_opi5.TC_PA: b"tc"})
        branch = struct.unpack_from("<I", image)[0]
        self.assertEqual(branch >> 26, 0b000101)
        self.assertEqual(pack_opi5.LOAD_PA + (branch & 0x3ffffff) * 4, pack_opi5.EL2_PA)
        self.assertEqual(struct.unpack_from("<Q", image, 16)[0], len(image))
        self.assertEqual(image[56:60], b"ARM\x64")
        self.assertEqual(image[pack_opi5.EL2_PA - pack_opi5.LOAD_PA:][:4], b"stub")
        self.assertEqual(image[-2:], b"tc")

    def test_overlapping_parts_are_refused(self):
        for parts in ({pack_opi5.TC_PA: bytes(8), pack_opi5.TC_PA + 4: b"x"}, {pack_opi5.LOAD_PA: b"x"}):
            with self.subTest(parts=list(parts)), self.assertRaises(ValueError):
                pack_opi5.layout(parts)

    def test_board_memory_avoids_registers_and_firmware_reservations(self):
        end = pack_opi5.PHYS_BASE + rk.RK3588.mem_size
        self.assertLessEqual(end, 0xdf800000)  # first reservation below 4 GiB in the board's /proc/iomem
        self.assertLessEqual(end, rk.RK3588.mmio_pa)
        self.assertTrue(pack_opi5.LOAD_PA <= rk.RK3588.rtc_pa < pack_opi5.TC_PA)

    def test_boot_args(self):
        ba = pack_opi5.build_boot_args(rk.RK3588, 0x1234, "serial=3")
        self.assertEqual(struct.unpack_from("<QQQ", ba, 8),
                         (pack_opi5.VIRT_BASE, pack_opi5.PHYS_BASE, rk.RK3588.mem_size))
        self.assertEqual(struct.unpack_from("<I", ba, 0x68)[0], 0x1234)
        self.assertEqual(ba[0x6c:0x75], b"serial=3\0")
        with self.assertRaises(ValueError):
            pack_opi5.build_boot_args(rk.RK3588, 1, "x" * 1024)

    def test_only_the_board_switches_on_its_drivers(self):
        self.assertEqual(rk.RK3588.driver_args, "malum_rk3588=1")
        self.assertEqual(rk.QEMU_VIRT.driver_args, "")  # QEMU has none of the hardware they would reach for

    def test_kernel_data_starts_above_the_ramdisk(self):
        size = 0x16400000
        top = struct.unpack_from("<Q", pack_opi5.build_boot_args(rk.RK3588, 1, "", size), 32)[0]
        self.assertGreaterEqual(top, pack_opi5.RD_PA + size)
        self.assertLess(top, pack_opi5.PHYS_BASE + rk.RK3588.mem_size)


if __name__ == "__main__":
    unittest.main()
