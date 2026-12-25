"""The Raspberry Pi 5 (BCM2712) half of malum_pack.py: memory map, DeviceTree and Stage-1 board code."""
from __future__ import annotations

import struct

from appledt import DeviceTree, Property
import radio_firmware

STAGE_ADDR      = 0x00080000
MBOX_BUF_PA     = 0x06000000
INITRD_STAGE_PA = 0x08000000  # Optional 358 MiB initramfs staging (if used)
CONSOLE_UART_PA = {"rp1": 0x1c00030000, "debug": 0x107d001000}  # RP1 UART0 (GPIO14/15), J14 debug UART
ARM_IO_BASE     = 0x1000000000
VC_MBOX_PA      = 0x107c013880

EL2_PA         = 0x40080000
PHYS_BASE      = 0x42F04000  # radio_firmware.py uses the 1 MiB below 0x42F00000
VIRT_BASE = 0xfffffe0006F04000
MEM_SIZE  = 0xBC000000        # ~2.93 GiB (safe on both 4 GB & 8 GB Pi 5; expandable to 7 GiB)
FB_RESERVE = 0x400000         # 4 MiB fallback framebuffer at the top of RAM, outside dram-size
PANIC_SIZE = 0x100000         # 1 MiB panic log (/pram) just below it, inside dram-size, outside /memory
TC_PA     = 0x42F04000
KC_PA     = 0x43004000
DT_PA     = 0x48200000
BA_PA     = 0x48280000
RD_PA     = 0x48400000


def add_v3d_node(dt: DeviceTree) -> None:
    # Register BCM2712 V3D 7.1 GPU node under /arm-io with its hardware GIC-400 SPIs
    # (verified from bcm2712-rpi-5-b.dtb & Linux drivers/gpu/drm/v3d/v3d_irq.c):
    #   source 0: HUB   (TFU + MMU) = GIC_SPI 250 -> INTID 282, level-high (kIOInterruptTypeLevel=1)
    #   source 1: CORE0 (CL + CSD)  = GIC_SPI 249 -> INTID 281, level-high (kIOInterruptTypeLevel=1)
    v3d_path = "/device-tree/arm-io/v3d"
    gic_phandle = dt.get("/device-tree/arm-io/gic", "AAPL,phandle")
    if v3d_path in dt.nodes or len(gic_phandle) != 4 or not any(gic_phandle):
        raise ValueError("unexpected vma2 V3D node or invalid GIC phandle")
    dt.nodes[v3d_path] = {
        "name": Property("name", b"v3d\x00"),
        "compatible": Property("compatible", b"malum,pi5-v3d\x00"),
        "reg": Property("reg", struct.pack("<QQQQ", 0x02000000, 0x4000, 0x02008000, 0x6000)),
        "interrupt-parent": Property("interrupt-parent", gic_phandle),
        "interrupts": Property("interrupts", struct.pack("<IIII", 282, 1, 281, 1)),
    }
    dt.children.setdefault("/device-tree/arm-io", []).append(v3d_path)
    dt.children[v3d_path] = []


def add_bt_uart_node(dt: DeviceTree) -> None:
    """The UART behind Bluetooth, for its interrupt: serial@7d50c000 in bcm2712-rpi-5-b.dtb, GIC SPI 276, level-high."""
    path = "/device-tree/arm-io/bt-uart"
    gic_phandle = dt.get("/device-tree/arm-io/gic", "AAPL,phandle")
    if path in dt.nodes or len(gic_phandle) != 4 or not any(gic_phandle):
        raise ValueError("unexpected Bluetooth UART node or invalid GIC phandle")
    # /arm-io maps 0x10_0000_0000 upwards.
    dt.nodes[path] = {
        "name": Property("name", b"bt-uart\x00"),
        "compatible": Property("compatible", b"malum,pi5-bt-uart\x00"),
        "reg": Property("reg", struct.pack("<QQ", 0x7d50c000, 0x20)),
        "interrupt-parent": Property("interrupt-parent", gic_phandle),
        "interrupts": Property("interrupts", struct.pack("<II", 276 + 32, 1)),
    }
    dt.children.setdefault("/device-tree/arm-io", []).append(path)
    dt.children[path] = []


def add_sd_card_node(dt: DeviceTree) -> None:
    """The microSD controller, for its interrupt: sdio1, mmc@fff000 in bcm2712-rpi-5-b.dtb, GIC SPI 273, level-high."""
    path = "/device-tree/arm-io/sd-card"
    gic_phandle = dt.get("/device-tree/arm-io/gic", "AAPL,phandle")
    if path in dt.nodes or len(gic_phandle) != 4 or not any(gic_phandle):
        raise ValueError("unexpected SD controller node or invalid GIC phandle")
    dt.nodes[path] = {
        "name": Property("name", b"sd-card\x00"),
        "compatible": Property("compatible", b"malum,pi5-sd-card\x00"),
        "reg": Property("reg", struct.pack("<QQ", 0xfff000, 0x600)),
        "interrupt-parent": Property("interrupt-parent", gic_phandle),
        "interrupts": Property("interrupts", struct.pack("<II", 273 + 32, 1)),
    }
    dt.children.setdefault("/device-tree/arm-io", []).append(path)
    dt.children[path] = []


def add_nvme_msi_node(dt: DeviceTree) -> None:
    """MIP1 turns PCIe1's first MSI vector into GIC SPI 255, an edge. From Pectin b4afe8d by Cosmo."""
    path = "/device-tree/arm-io/nvme-msi"
    gic_phandle = dt.get("/device-tree/arm-io/gic", "AAPL,phandle")
    if path in dt.nodes or len(gic_phandle) != 4 or not any(gic_phandle):
        raise ValueError("unexpected NVMe MSI node or invalid GIC phandle")
    dt.nodes[path] = {
        "name": Property("name", b"nvme-msi\x00"),
        "compatible": Property("compatible", b"brcm,bcm2712-mip\x00"),
        "reg": Property("reg", struct.pack("<QQ", 0x131000, 0xc0)),
        "interrupt-parent": Property("interrupt-parent", gic_phandle),
        "interrupts": Property("interrupts", struct.pack("<II", 255 + 32, 0)),
    }
    dt.children.setdefault("/device-tree/arm-io", []).append(path)
    dt.children[path] = []


def set_pi5_timebase(dt: DeviceTree) -> None:
    # The paired EL3 armstub measures the rate. EL2 checks CNTFRQ on each core.
    cpus = [f"/device-tree/cpus/cpu{i}" for i in range(4)]
    if not all(cpu in dt.nodes for cpu in cpus):
        raise ValueError("Missing Pi 5 CPU node in the vma2 DeviceTree")
    dt.set_u32("/device-tree", "clock-frequency", 24_000_000)
    for cpu in cpus:
        dt.put_u64(cpu, "timebase-frequency", 24_000_000)
        dt.put_u64(cpu, "fixed-frequency", 24_000_000)


def describe_machine(dt: DeviceTree, uart_pa: int, keep_rtc: bool) -> None:
    """Turn the vma2 template's product, CPU and /arm-io nodes into a Pi 5's."""
    # About This Mac name and Chip; put: the stock /product node has no product-soc-name
    dt.set("/device-tree/product", "product-name", b"Raspberry Pi 5\x00")
    dt.set("/device-tree/product", "product-description", b"Raspberry Pi 5 running Project Malum\x00")
    dt.put("/device-tree/product", "product-soc-name", b"Broadcom BCM2712\x00")

    # 4 Cortex-A76 cores (vmpidr_el2 virtualizes MPIDR=0..3 so cpuN/reg stays 0..3!)
    for i in range(4, 32):
        p_cpu = f"/device-tree/cpus/cpu{i}"
        if p_cpu in dt.nodes:
            del dt.nodes[p_cpu]
            if p_cpu in dt.children.get("/device-tree/cpus", []):
                dt.children["/device-tree/cpus"].remove(p_cpu)
    for i in range(4):
        p_cpu = f"/device-tree/cpus/cpu{i}"
        dt.set(p_cpu, "clock-frequency", struct.pack("<Q", 2700000000))
        dt.set(p_cpu, "state", b"running\x00" if i == 0 else b"waiting\x00")

    # BCM2712 + RP1 high-MMIO /arm-io window: 0x10_0000_0000 .. 0x1f_ffff_ffff
    dt.set("/device-tree/arm-io", "ranges", struct.pack("<QQQ", 0, 0x1000000000, 0x1000000000))
    dt.set("/device-tree/arm-io/uart0", "reg", struct.pack("<QQ", uart_pa - ARM_IO_BASE, 0x1000))
    dt.set("/device-tree/arm-io/gic", "compatible", b"ARM,gicv2\x00")
    dt.set("/device-tree/arm-io/gic", "reg", struct.pack("<QQQQ", 0x7fff9000, 0x1000, 0x7fffa000, 0x2000))  # GIC-400!

    drops = ["pcie", "aes", "avp-ctrr", "avp-rtc", "avp-sealed-registers", "gfx", "pl061-buttons", "pvpanic",
             # Paravirt IOSurface mapper: its reg (0x20210000) lands on real BCM2712 MMIO through the arm-io
             # ranges, and the APV-IOSFC driver writing there stops every core from seeing GIC-400 nIRQ.
             "iosurface-mapper"]
    if not keep_rtc:
        drops.append("pl031-rtc")
    else:
        dt.set("/device-tree/arm-io/pl031-rtc", "reg", struct.pack("<QQ", 0x7c003000, 0x1000))
    for drop in drops:
        dp = f"/device-tree/arm-io/{drop}"
        if dp in dt.children.get("/device-tree/arm-io", []):
            dt.children["/device-tree/arm-io"].remove(dp)
            del dt.nodes[dp]
    if "/device-tree/port-virtual-1" in dt.children.get("/device-tree", []):
        dt.children["/device-tree"].remove("/device-tree/port-virtual-1")
        del dt.nodes["/device-tree/port-virtual-1"]


def add_peripheral_nodes(dt: DeviceTree) -> None:
    """The nodes and /chosen slots the kext's Pi 5 drivers look for."""
    gic_phandle = dt.get("/device-tree/arm-io/gic", "AAPL,phandle")
    wifi_path = "/device-tree/arm-io/sdio2"
    dt.nodes[wifi_path] = {
        "name": Property("name", b"sdio2\x00"),
        "compatible": Property("compatible", b"brcm,bcm2712-sdhci\x00"),
        "reg": Property("reg", struct.pack("<QQ", 0x01100000, 0x600)),
        "interrupt-parent": Property("interrupt-parent", gic_phandle),
        "interrupts": Property("interrupts", struct.pack("<II", 306, 1)),
    }
    dt.children.setdefault("/device-tree/arm-io", []).append(wifi_path)
    dt.children[wifi_path] = []
    add_bt_uart_node(dt)
    dt.put("/device-tree/chosen", "pi5-wifi-firmware", bytes(radio_firmware.WIFI_DESC_BYTES))
    dt.put("/device-tree/chosen", "pi5-bluetooth-hcd", bytes(radio_firmware.HCD_DESC_BYTES))

    # Register display-subsystem node under /arm-io so IOMobileFramebuffer.framework's
    # getDisplayListNumber() counts the reference framebuffer.
    disp_path = "/device-tree/arm-io/disp0"
    dt.nodes[disp_path] = {
        "name": Property("name", b"disp0\x00"),
        "device_type": Property("device_type", b"display-subsystem\x00"),
        "compatible": Property("compatible", b"malum,pi5-display\x00"),
    }
    dt.children.setdefault("/device-tree/arm-io", []).append(disp_path)
    dt.children[disp_path] = []
    add_v3d_node(dt)
    add_sd_card_node(dt)
    add_nvme_msi_node(dt)

    # BCM2712 MIP0 (RP1 MSI-X) interrupt controller node: 7 edge-triggered GIC-400 SPIs
    # starting at INTID 160 (SPI 128). 0 to 5 are the 40-pin header's, 6 is Ethernet's. Ported from Pectin (github.com/Cosmo/pectin, 60541f9).
    gic_phandle = dt.nodes["/device-tree/arm-io/gic"]["AAPL,phandle"].value
    rp1_msi_path = "/device-tree/arm-io/rp1-msi"
    dt.nodes[rp1_msi_path] = {
        "name": Property("name", b"rp1-msi\x00"),
        "compatible": Property("compatible", b"brcm,bcm2712-mip\x00"),
        "reg": Property("reg", struct.pack("<QQ", 0x130000, 0xc0)),
        "interrupt-parent": Property("interrupt-parent", gic_phandle),
        "interrupts": Property("interrupts", struct.pack("<14I", *(x for n in range(160, 167) for x in (n, 0)))),
    }
    dt.children.setdefault("/device-tree/arm-io", []).append(rp1_msi_path)
    dt.children[rp1_msi_path] = []


# Stage-1: x0 = NUL-terminated string, x20 = PL011 base.
STAGE1_PUTS = """puts:
    ldrb    w1, [x0], #1
    cbz     w1, 2f
1:  ldr     w2, [x20, #0x18]
    tbnz    w2, #5, 1b
    str     w1, [x20, #0x00]
    b       puts
2:  ret
"""

STAGE1_BOARD_DATA = """.balign 16
mbox_req:
    .word 144, 0
    .word 0x00048003, 8, 8, 1024, 768
    .word 0x00048004, 8, 8, 1024, 768
    .word 0x00048009, 8, 8, 0, 0
    .word 0x00048005, 4, 4, 32
    .word 0x00048006, 4, 4, 0
    .word 0x00040001, 8, 4, 4096, 0
    .word 0x00040008, 4, 4, 0
    .word 0, 0

"""


def framebuffer_asm(ba_pa: int) -> str:
    """Stage-1 code that asks the VideoCore for a framebuffer and writes it into boot_args at ba_pa."""
    return f"""    /* Query Pi 5 VideoCore Property Mailbox for real 1024x768x32 HDMI framebuffer */
    ldr     x21, ={hex(MBOX_BUF_PA)}
    adr     x22, mbox_req
    mov     x23, #0
mbox_cp:
    ldr     w0, [x22, x23]
    str     w0, [x21, x23]
    add     x23, x23, #4
    cmp     x23, #144
    b.lo    mbox_cp
    dc      civac, x21
    add     x0, x21, #64
    dc      civac, x0
    add     x0, x21, #128
    dc      civac, x0
    dsb     sy

    ldr     x24, ={hex(VC_MBOX_PA)}
    mov     w25, #0x40000
mbox_wait_tx:
    ldr     w0, [x24, #0x18]
    tbz     w0, #31, mbox_send
    subs    w25, w25, #1
    b.ne    mbox_wait_tx
    b       mbox_done
mbox_send:
    orr     w0, w21, #8
    str     w0, [x24, #0x20]
    dsb     sy

    mov     w25, #0x100000
mbox_wait_rx:
    ldr     w0, [x24, #0x18]
    tbnz    w0, #30, mbox_rx_spin
    ldr     w1, [x24, #0x00]
    and     w2, w1, #0xf
    cmp     w2, #8
    b.eq    mbox_got_rx
mbox_rx_spin:
    subs    w25, w25, #1
    b.ne    mbox_wait_rx
    b       mbox_done
mbox_got_rx:
    dc      ivac, x21
    add     x0, x21, #64
    dc      ivac, x0
    add     x0, x21, #128
    dc      ivac, x0
    dsb     sy
    ldr     w0, [x21, #4]
    ldr     w1, =0x80000000
    cmp     w0, w1
    b.ne    mbox_done
    ldr     w26, [x21, #112]
    and     w26, w26, #0x3fffffff
    ldr     w27, [x21, #132]
    cbz     w26, mbox_done
    /* Patch boot_args.Video at {hex(ba_pa)} + 40 */
    ldr     x1, ={hex(ba_pa)}
    uxtw    x2, w26
    str     x2, [x1, #40]
    mov     x2, #1
    str     x2, [x1, #48]
    uxtw    x2, w27
    str     x2, [x1, #56]
    mov     x2, #1024
    str     x2, [x1, #64]
    mov     x2, #768
    str     x2, [x1, #72]
    mov     x2, #32
    str     x2, [x1, #80]
    adr     x0, msg_fb_ok
    bl      puts
mbox_done:

"""
