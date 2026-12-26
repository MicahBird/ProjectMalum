"""The Orange Pi 5 (RK3588S) half of pack_opi5.py: addresses, DeviceTree edits and XNU's serial routines."""
from __future__ import annotations

import struct
from dataclasses import dataclass

from appledt import DeviceTree


@dataclass(frozen=True)
class Board:
    uart_pa: int
    uart_is_8250: bool
    mmio_pa: int
    mmio_size: int
    gicd_pa: int
    gicr_pa: int
    its_pa: int
    rtc_pa: int
    mem_size: int


# GIC-600 and UART2 as in the board's own DeviceTree. MMIO starts at 0xf0000000, so memory stops short of it; the
# rest of the board's RAM is not used yet. RK3588 has no PL031: XNU's driver is pointed at a page of zeros below
# dram-base that the image carries, so wall-clock time does not advance.
RK3588 = Board(uart_pa=0xfeb50000, uart_is_8250=True, mmio_pa=0xf0000000, mmio_size=0x10000000,
               gicd_pa=0xfe600000, gicr_pa=0xfe680000, its_pa=0xfe640000,
               rtc_pa=0x42000000, mem_size=0x9C000000)
# QEMU -M virt, to test the image's layout and DeviceTree without a board.
QEMU_VIRT = Board(uart_pa=0x09000000, uart_is_8250=False, mmio_pa=0x08000000,
                  mmio_size=0x38000000, gicd_pa=0x08000000, gicr_pa=0x080a0000,
                  its_pa=0x08080000, rtc_pa=0x09010000, mem_size=0x9C000000)

COUNTER_HZ = 24_000_000
# vma2's virtual devices. Left in, their drivers would touch whatever is at those addresses.
ABSENT_NODES = ("pcie", "aes", "avp-ctrr", "avp-rtc", "avp-sealed-registers", "gfx", "iosurface-mapper",
                "pl061-buttons", "pvpanic")


def remove_node(dt: DeviceTree, parent: str, name: str) -> None:
    path = f"{parent}/{name}"
    if path in dt.children.get(parent, []):
        dt.children[parent].remove(path)
        del dt.nodes[path]


def describe_machine(dt: DeviceTree, board: Board) -> None:
    """Turn the vma2 template into one core of an Orange Pi 5."""
    dt.set("/device-tree/product", "product-name", b"Orange Pi 5\x00")
    dt.set("/device-tree/product", "product-description", b"Orange Pi 5 running Project Malum\x00")
    dt.put("/device-tree/product", "product-soc-name", b"Rockchip RK3588S\x00")
    dt.set_u32("/device-tree", "clock-frequency", COUNTER_HZ)

    # One core for now, the Cortex-A55 that U-Boot runs on.
    if "/device-tree/cpus/cpu0" not in dt.nodes:
        raise ValueError("Missing cpu0 in the vma2 DeviceTree")
    for i in range(1, 32):
        remove_node(dt, "/device-tree/cpus", f"cpu{i}")
    dt.set("/device-tree/cpus/cpu0", "state", b"running\x00")
    for name in ("timebase-frequency", "fixed-frequency"):
        dt.put_u64("/device-tree/cpus/cpu0", name, COUNTER_HZ)
    dt.put_u64("/device-tree/cpus/cpu0", "clock-frequency", 1_800_000_000)

    # XNU takes the first range as the SoC's registers; its base must not be 0. A PL031 stand-in outside that
    # window gets a second range.
    ranges = [(0, board.mmio_pa, board.mmio_size)]
    if not board.mmio_pa <= board.rtc_pa < board.mmio_pa + board.mmio_size:
        ranges.append((board.mmio_size, board.rtc_pa, 0x1000))
    dt.set("/device-tree/arm-io", "ranges", b"".join(struct.pack("<QQQ", *entry) for entry in ranges))

    def reg(path: str, *windows: tuple[int, int]) -> None:
        cells = []
        for pa, size in windows:
            child, parent, _ = next(r for r in ranges if r[1] <= pa < r[1] + r[2])
            cells += [child + pa - parent, size]
        dt.set(path, "reg", struct.pack(f"<{len(cells)}Q", *cells))

    # XNU picks its serial routines by "arm,pl011"; patch_serial() makes those drive the 8250.
    reg("/device-tree/arm-io/uart0", (board.uart_pa, 0x1000))
    reg("/device-tree/arm-io/gic", (board.gicd_pa, 0x10000), (board.gicr_pa, 0x100000), (board.its_pa, 0x20000))
    reg("/device-tree/arm-io/pl031-rtc", (board.rtc_pa, 0x1000))
    for name in ABSENT_NODES:
        remove_node(dt, "/device-tree/arm-io", name)
    remove_node(dt, "/device-tree", "port-virtual-1")


# XNU 26B131's PL011 routines for a DW 8250 with 32-bit registers: (address, original words, new words).
# Data is at offset 0 on both. Status moves from PL011's FR at 0x18 to the 8250's LSR at 0x14.
_LDR_LSR = 0xb9401508  # ldr w8, [x8, #0x14]
_NOP = 0xd503201f
SERIAL_PATCHES = (
    # init: U-Boot has already set 115200 8N1 and enabled the FIFOs -> ret
    (0xfffffe000a7f9a24, (0x90002428,), (0xd65f03c0,)),
    # transmit ready: !FR.TXFF -> LSR.THRE (ubfx w0, w8, #5, #1)
    (0xfffffe000a7f9a14, (0xb9401908, 0x52800029, 0x0a681520), (_LDR_LSR, 0x53051500, _NOP)),
    # receive ready: !FR.RXFE -> LSR.DR (and w0, w8, #1)
    (0xfffffe000a7f99ec, (0xb9401908, 0x52800029, 0x0a681120), (_LDR_LSR, 0x12000100, _NOP)),
)


def patch_serial(kc: bytearray, virt_base: int) -> None:
    """Rewrite the serial routines; refuse any kernel whose words differ, before changing anything."""
    for va, orig, _ in SERIAL_PATCHES:
        got = struct.unpack_from(f"<{len(orig)}I", kc, va - virt_base)
        if got != orig:
            raise ValueError(f"unexpected serial code at {va:#x}: {[hex(w) for w in got]}")
    for va, _, new in SERIAL_PATCHES:
        struct.pack_into(f"<{len(new)}I", kc, va - virt_base, *new)
