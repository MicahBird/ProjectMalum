"""The Orange Pi 5 (RK3588S) half of pack_opi5.py: addresses, DeviceTree edits and kernel patches."""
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
    gicr_size: int  # 128 KiB per core
    its_pa: int
    rtc_pa: int
    mem_size: int
    cpus: tuple[int, ...]  # MPIDR affinities, boot core first
    cores_in_aff1: bool
    driver_args: str = ""  # boot-args that switch on the board's drivers in malum-kext
    raise_cpu_clocks: bool = False  # the EL2 stub programs the RK3588's CRU (rk3588_clocks.h)
    firmware_framebuffer: bool = False  # the EL2 stub hands XNU the screen U-Boot set up (rk3588_fb.h)


# GIC-600 and UART2 as in the board's own DeviceTree. MMIO starts at 0xf0000000, so memory stops short of it; the
# rest of the board's RAM is not used yet. RK3588 has no PL031: XNU's driver is pointed at a page of zeros below
# dram-base that the image carries, so wall-clock time does not advance.
# Where the EL2 stub saves U-Boot's x0, its device tree: the free page above the boot core's stack, below XNU's RAM.
FDT_HANDOFF_PA = 0x4007f000

RK3588 = Board(uart_pa=0xfeb50000, uart_is_8250=True, mmio_pa=0xf0000000, mmio_size=0x10000000,
               gicd_pa=0xfe600000, gicr_pa=0xfe680000, gicr_size=0x100000,
               its_pa=0xfe640000,
               rtc_pa=0x42000000, mem_size=0x9C000000,
               cpus=tuple(core << 8 for core in range(8)), cores_in_aff1=True,  # 4 x A55, then 4 x A76
               driver_args="malum_rk3588=1", raise_cpu_clocks=True,
               firmware_framebuffer=True)
# QEMU -M virt, to test the image's layout and DeviceTree without a board.
QEMU_VIRT = Board(uart_pa=0x09000000, uart_is_8250=False, mmio_pa=0x08000000,
                  mmio_size=0x38000000, gicd_pa=0x08000000, gicr_pa=0x080a0000, gicr_size=0xf60000,
                  its_pa=0x08080000, rtc_pa=0x09010000, mem_size=0x9C000000, cpus=(0, 1, 2, 3), cores_in_aff1=False)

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
    """Turn the vma2 template into an Orange Pi 5 with board.cpus."""
    dt.set("/device-tree/product", "product-name", b"Orange Pi 5\x00")
    dt.set("/device-tree/product", "product-description", b"Orange Pi 5 running Project Malum\x00")
    dt.put("/device-tree/product", "product-soc-name", b"Rockchip RK3588S\x00")
    dt.set_u32("/device-tree", "clock-frequency", COUNTER_HZ)

    # XNU matches a core's "reg" against MPIDR_EL1, and its GIC driver does the same with each redistributor.
    cpus = [f"/device-tree/cpus/cpu{i}" for i in range(len(board.cpus))]
    if not all(cpu in dt.nodes for cpu in cpus):
        raise ValueError(f"The vma2 DeviceTree has no {len(cpus)} CPU nodes")
    for i in range(len(cpus), 32):
        remove_node(dt, "/device-tree/cpus", f"cpu{i}")
    for i, (cpu, affinity) in enumerate(zip(cpus, board.cpus)):
        dt.set_u32(cpu, "reg", affinity)
        dt.set_u32(cpu, "cpu-id", i)
        dt.set(cpu, "state", b"running\x00" if i == 0 else b"waiting\x00")
        for name in ("timebase-frequency", "fixed-frequency"):
            dt.put_u64(cpu, name, COUNTER_HZ)
        dt.put_u64(cpu, "clock-frequency", 1_800_000_000)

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
    reg("/device-tree/arm-io/gic", (board.gicd_pa, 0x10000), (board.gicr_pa, board.gicr_size), (board.its_pa, 0x20000))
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


# The reset path finds a waking core's data by MPIDR Aff0 alone, which is 0 on every RK3588 core. XNU's other
# lookups use Aff1 and Aff0: and x0, x15, #0xff -> and x0, x15, #0xffff
AFF1_PATCHES = ((0xfffffe0009ed0414, (0x92401de0,), (0x92403de0,)),)


def patch_kernel(kc: bytearray, virt_base: int, board: Board) -> None:
    """Apply the board's patches; refuse any kernel whose words differ, before changing anything."""
    patches = (SERIAL_PATCHES if board.uart_is_8250 else ()) + (AFF1_PATCHES if board.cores_in_aff1 else ())
    for va, orig, _ in patches:
        got = struct.unpack_from(f"<{len(orig)}I", kc, va - virt_base)
        if got != orig:
            raise ValueError(f"unexpected code at {va:#x}: {[hex(w) for w in got]}")
    for va, _, new in patches:
        struct.pack_into(f"<{len(new)}I", kc, va - virt_base, *new)
