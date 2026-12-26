#!/usr/bin/env python3
"""Pack the translated, shim-injected 26B131 kernel into an experimental Orange Pi 5 image for U-Boot's booti.

The image is flat: every part sits at its final physical address relative to the load address, 0x40000000, so
nothing is copied at boot. At U-Boot's prompt:
    tftpboot 0x40000000 opi5-kernel.img
    booti 0x40000000 - ${fdtcontroladdr}
With --ramdisk, XNU roots from the IPSW's restore ramdisk and runs its launchd. With --root-system, it roots
from the System volume of an installed disk, which needs the NVMe driver in the kernel (build_malum_kext.py
--board rk3588) and every trust cache of the IPSW. With neither, it waits for a root device.
"""
from __future__ import annotations

import argparse
import dataclasses
import os
import struct
import subprocess
import tempfile
from pathlib import Path

import trustcache
from appledt import DeviceTree
from board_bcm2712 import BA_PA, DT_PA, EL2_PA, KC_PA, PHYS_BASE, RD_PA, TC_PA, VIRT_BASE  # the EL2 stub's layout
from board_rk3588 import FDT_HANDOFF_PA, QEMU_VIRT, RK3588, Board, describe_machine, patch_kernel
from extract_ipsw import apfs_from_disk, unwrap_im4p
from malum_pack import ROOT_MATCH_SYSTEM, drop_product_util
from nvram import NVRAMBootSpec, empty_bank

SRC = Path(__file__).resolve().parent
WORK = Path(os.environ.get("MALUM_WORK_DIR", "build/work"))
DOWNLOADS = Path(os.environ.get("MALUM_DOWNLOADS_DIR", "build/downloads/macos27-27.2.1-26B131"))

LOAD_PA = 0x40000000
KERNEL_VB = 0xfffffe0007004000  # the kernelcache's own link address
BOOT_ARGS = "debug=0x14e serial=3 -v -noprogressonce keepsyms=1 -vm_compressor_wk_sw"


def build_el2(board: Board) -> bytes:
    with tempfile.TemporaryDirectory() as temp:
        elf, raw = Path(temp) / "el2.elf", Path(temp) / "el2.bin"
        subprocess.run(["aarch64-linux-gnu-gcc", "-ffreestanding", "-nostdlib", "-Os", "-Wall", "-Wextra", "-Werror",
                        "-mcpu=cortex-a76", "-mgeneral-regs-only", "-mstrict-align",
                        f"-DMALUM_FDT_HANDOFF={FDT_HANDOFF_PA:#x}", "-DMALUM_REPORT_CLOCK",
                        *(["-DMALUM_RK3588_CLOCKS"] if board.raise_cpu_clocks else []),
                        *([f"-DMALUM_XNU_END={PHYS_BASE + board.mem_size:#x}ULL"] if board.firmware_framebuffer else []),
                        *(["-DMALUM_UART_8250"] if board.uart_is_8250 else []),
                        *(["-DMALUM_CPU_AFF1"] if board.cores_in_aff1 else []),
                        "-Wl,--build-id=none", "-Wl,-T," + str(SRC / "malum_el2.ld"),
                        str(SRC / "malum_el2.S"), str(SRC / "malum_el2.c"), "-o", str(elf)], check=True)
        subprocess.run(["aarch64-linux-gnu-objcopy", "-O", "binary", str(elf), str(raw)], check=True)
        return raw.read_bytes()


def build_device_tree(template: bytes, board: Board, trustcache_size: int, ramdisk_size: int = 0,
                      root_system: bool = False) -> bytes:
    dt = DeviceTree(template)
    dt.resolve_placeholders()
    describe_machine(dt, board)
    dt.set("/device-tree", "platform-name", b"vma2macos\x00")
    chosen = "/device-tree/chosen"
    dt.put_u64(chosen, "dram-base", PHYS_BASE)
    dt.put_u64(chosen, "dram-size", board.mem_size)
    dt.put(chosen, "random-seed", os.urandom(256))
    dt.put(chosen, "protected-data-access", bytes(4))
    dt.put(chosen, "sepfw-load-at-boot", bytes(4))
    # No SEP and no iBoot System Container, as malum_pack.py has it for the Pi.
    dt.nodes.get("/device-tree/defaults", {}).pop("has-xart", None)
    dt.nodes.get("/device-tree/defaults", {}).pop("force-sep-nonce", None)
    dt.nodes.get("/device-tree/filesystems-props", {}).pop("isc_size", None)
    drop_product_util(dt)
    if root_system:  # preferred over rd=, since APFS container numbers vary between boots
        dt.put(chosen, "root-matching", ROOT_MATCH_SYSTEM)
    bank = empty_bank(NVRAMBootSpec(format="chrp-v2", bank_size=0x4000, bank_count=1, common_end=0x2000))
    dt.put(chosen, "nvram-proxy-data", bank)
    dt.put(chosen, "malum-nvram-bank", bank)  # the kext's controller starts from this
    for name, value in (("bank-size", 0x4000), ("bank-count", 1), ("current-bank", 0), ("total-size", 0x4000)):
        dt.put(chosen, f"nvram-{name}", struct.pack("<I", value))
    dt.set("/device-tree/memory", "reg", struct.pack("<QQ", PHYS_BASE, board.mem_size))
    dt.put(chosen + "/memory-map", "TrustCache", struct.pack("<QQ", TC_PA, trustcache_size))
    if ramdisk_size:
        dt.put(chosen + "/memory-map", "RAMDisk", struct.pack("<QQ", RD_PA, ramdisk_size))
    return dt.serialize()


def build_boot_args(board: Board, dt_size: int, cmdline: str, ramdisk_size: int = 0) -> bytes:
    encoded = cmdline.encode("ascii")
    if len(encoded) >= 1024:
        raise ValueError("boot-args do not fit in boot_args.CommandLine")
    end_of_payload = RD_PA + ramdisk_size if ramdisk_size else BA_PA + 0x10000
    top_of_kernel_data = (end_of_payload + 0x3fffff) & ~0x3fffff
    ba = bytearray(0x1000)
    struct.pack_into("<HH", ba, 0, 2, 2)
    struct.pack_into("<QQQQ", ba, 8, VIRT_BASE, PHYS_BASE, board.mem_size, top_of_kernel_data)
    struct.pack_into("<Q", ba, 0x60, VIRT_BASE + (DT_PA - PHYS_BASE))
    struct.pack_into("<I", ba, 0x68, dt_size)
    ba[0x6c:0x6c + len(encoded)] = encoded
    struct.pack_into("<Q", ba, 0x478, board.mem_size)
    return bytes(ba)


def image_header(size: int) -> bytes:
    """An arm64 Image header whose first instruction branches to the EL2 stub."""
    branch = 0x14000000 | (EL2_PA - LOAD_PA) // 4
    # text_offset 0; flags: little-endian, 4 KiB pages, may stay where it was loaded.
    return struct.pack("<IIQQQQQQ4sI", branch, 0, 0, size, 0x0a, 0, 0, 0, b"ARM\x64", 0)


def layout(parts: dict[int, bytes]) -> bytes:
    """One flat image from {physical address: bytes}; refuse overlaps."""
    end = max(pa + len(data) for pa, data in parts.items())
    image = bytearray(end - LOAD_PA)
    previous_end = LOAD_PA + 64  # the header
    for pa, data in sorted(parts.items()):
        if pa < previous_end:
            raise ValueError(f"image parts overlap at {pa:#x}")
        image[pa - LOAD_PA:pa - LOAD_PA + len(data)] = data
        previous_end = pa + len(data)
    image[:64] = image_header(len(image))
    return bytes(image)


def pack(kernel: bytes, template: bytes, trustcache: bytes, el2: bytes, board: Board, cmdline: str,
         ramdisk: bytes | None = None, root_system: bool = False) -> bytes:
    if root_system and ramdisk is not None:
        raise ValueError("the root is either the ramdisk or the installed system")
    kc = bytearray(kernel)
    patch_kernel(kc, KERNEL_VB, board)
    if trustcache[:1] == b"0":  # IM4P
        trustcache = unwrap_im4p(trustcache)
    tc = struct.pack("<II", 1, 8) + trustcache
    container = apfs_from_disk(ramdisk) if ramdisk is not None else b""
    if container:
        cmdline += " rd=md0"
    if root_system:
        cmdline += " fips_mode=4"  # skips corecrypto's userspace self-test, as the Pi's installer does
    if board.driver_args:
        cmdline += " " + board.driver_args
    dt = build_device_tree(template, board, len(tc), len(container), root_system)
    parts = {EL2_PA: el2, TC_PA: tc, KC_PA: bytes(kc), DT_PA: dt,
             BA_PA: build_boot_args(board, len(dt), cmdline, len(container))}
    if container:
        parts[RD_PA] = container
    if LOAD_PA <= board.rtc_pa < TC_PA:
        parts[board.rtc_pa] = bytes(0x1000)
    return layout(parts)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--kernel", type=Path, default=WORK / "vma2_arm64_e.img")
    ap.add_argument("--device-tree", type=Path, default=DOWNLOADS / "DeviceTree.vma2macosap.bin")
    ap.add_argument("--trustcache", type=Path, required=True, nargs="+",
                    help="TrustCache files from the IPSW, raw or IM4P; several are merged into one")
    ap.add_argument("--root-system", action="store_true", help="root from an installed disk's System volume")
    ap.add_argument("--ramdisk", type=Path, help="the IPSW's restore ramdisk, as extract_ipsw.py --ramdisk writes it")
    ap.add_argument("--cpus", type=int, help="use only the first N cores (default: all of the board's)")
    ap.add_argument("--boot-args", default=BOOT_ARGS)
    ap.add_argument("--out", type=Path, default=WORK / "opi5-kernel.img")
    ap.add_argument("--qemu-virt", action="store_true", help="pack for QEMU's virt machine instead of the board")
    args = ap.parse_args()
    board = QEMU_VIRT if args.qemu_virt else RK3588
    if args.cpus is not None:
        if not 1 <= args.cpus <= len(board.cpus):
            ap.error(f"--cpus takes 1 to {len(board.cpus)}")
        board = dataclasses.replace(board, cpus=board.cpus[:args.cpus])
    caches = [path.read_bytes() for path in args.trustcache]
    if len(caches) > 1:
        caches = [trustcache.merge([unwrap_im4p(data) if data[:1] == b"0" else data for data in caches])]
    image = pack(args.kernel.read_bytes(), args.device_tree.read_bytes(), caches[0], build_el2(board), board,
                 args.boot_args, args.ramdisk.read_bytes() if args.ramdisk else None, args.root_system)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    partial = args.out.with_name(args.out.name + ".tmp")
    partial.write_bytes(image)
    os.replace(partial, args.out)
    print(f"Wrote {args.out}: {len(image)} bytes, load and boot at {LOAD_PA:#x}")


if __name__ == "__main__":
    main()
