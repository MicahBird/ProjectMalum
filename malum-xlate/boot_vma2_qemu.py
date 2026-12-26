#!/usr/bin/env python3
"""Boot Apple's 26B131 vma2 kernelcache, with Malum's EL1 shim, and its restore ramdisk on QEMU virt.

Inputs, from the repository root:
    python3 malum-xlate/extract_ipsw.py --ramdisk UniversalMac_27.2.1_26B131_Restore.ipsw
    python3 malum-xlate/malum_xlate.py
    python3 malum-xlate/inject_el1_shim.py
    python3 malum-xlate/boot_vma2_qemu.py --ramdisk-trustcache build/macos27-rootfs/<ramdisk>.dmg.trustcache

--two-security-states gives the guest the GIC that RK3588 does (GICD_CTLR.DS=0, non-secure Group 1 only). QEMU
then makes the first flash bank secure, and two accesses by Apple's virtual-platform driver, which otherwise land
there unnoticed, abort. A copy of the kernel with both skipped is booted; the input is left as it is.
"""
import argparse, os, struct, subprocess, sys
from pathlib import Path

if os.environ.get("MALUM_PROBES_DIR"): sys.path.insert(0, os.environ["MALUM_PROBES_DIR"])
from appledt import DeviceTree
from extract_ipsw import apfs_from_disk, unwrap_im4p
from board_bcm2712 import BA_PA, DT_PA, KC_PA, PHYS_BASE, RD_PA, TC_PA, VIRT_BASE  # the packer's layout
from nvram import NVRAMBootSpec, empty_bank

SRC  = Path(__file__).resolve().parent
WORK = Path(os.environ.get("MALUM_WORK_DIR", "build/work"))
DT_IN = Path(os.environ.get("MALUM_DOWNLOADS_DIR", "build/downloads/macos27-27.2.1-26B131")) / "DeviceTree.vma2macosap.bin"
# (address, original word, replacement) in the AppleVirtualPlatform kext, for --two-security-states only.
VMA2_VB = 0xfffffe0007004000
SECURE_FLASH_SKIPS = (
    (0xfffffe0008aaae80, 0x34000380, 0x1400001c),  # cbz w0 -> b: skip the read at offset 0x6cc
    (0xfffffe0008aa39ec, None, 0x52800000),        # bl <device start> -> mov w0, #0
)

ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
ap.add_argument("--kernel", type=Path, default=WORK / "vma2_arm64_e.img")
ap.add_argument("--ramdisk", type=Path, default=WORK / "ramdisk_gpt.raw")
ap.add_argument("--ramdisk-trustcache", type=Path, required=True, help="the ramdisk's TrustCache from the IPSW")
ap.add_argument("--two-security-states", action="store_true")
ap.add_argument("--serial", type=Path, default=WORK / "qemu_serial.log")
ap.add_argument("--seconds", type=int, default=180, help="stop QEMU after this long")
args = ap.parse_args()

KC_IMG, RD_IMG, TC_IMG = args.kernel, WORK / "vma2_qemu_ramdisk.raw", WORK / "vma2_qemu.trustcache"
RD_IMG.write_bytes(apfs_from_disk(args.ramdisk.read_bytes()))  # rd=md0 mounts a bare container
module = args.ramdisk_trustcache.read_bytes()
TC_IMG.write_bytes(struct.pack("<II", 1, 8) + (unwrap_im4p(module) if module[:1] == b"0" else module))
if args.two_security_states:
    kc = bytearray(KC_IMG.read_bytes())
    for va, orig, new in SECURE_FLASH_SKIPS:
        word = struct.unpack_from("<I", kc, va - VMA2_VB)[0]
        if not (word == orig if orig is not None else word >> 26 == 0x25):
            sys.exit(f"{KC_IMG}: unexpected instruction {word:#010x} at {va:#x}; not the 26B131 kernelcache")
        struct.pack_into("<I", kc, va - VMA2_VB, new)
    KC_IMG = WORK / "vma2_qemu_secure.img"
    KC_IMG.write_bytes(kc)

# 1. Compile & link vma2_el2.bin at 0x40080000
ld_script = SRC / "malum_el2.ld"
subprocess.run([
    "aarch64-linux-gnu-gcc", "-ffreestanding", "-nostdlib", "-O2", "-mcpu=cortex-a76",
    "-Wl,-T," + str(ld_script),
    str(SRC / "malum_el2.S"), str(SRC / "malum_el2.c"),
    "-o", str(WORK / "vma2_el2.elf")
], check=True)
subprocess.run([
    "aarch64-linux-gnu-objcopy", "-O", "binary",
    str(WORK / "vma2_el2.elf"), str(WORK / "vma2_el2.bin")
], check=True)
print(f"[BUILD] vma2_el2.bin: {(WORK / 'vma2_el2.bin').stat().st_size} bytes")

# 2. Patch DeviceTree.vma2macosap.bin for QEMU virt (4x Cortex-A76, GICv3, PL011 @ 0x09000000)
dt = DeviceTree(DT_IN.read_bytes())
dt.resolve_placeholders()

MEM_SIZE  = 0xBC000000  # ~2.93 GiB
TC_SZ     = TC_IMG.stat().st_size
RD_SZ     = RD_IMG.stat().st_size
TOP_KD    = ((RD_PA + RD_SZ) + 0x3fffff) & ~0x3fffff  # 4 MiB aligned above RAMDisk

QEMU_FREQ = 62500000
dt.set_u32("/device-tree", "clock-frequency", QEMU_FREQ)
dt.set("/device-tree", "platform-name", b"vma2macos\x00")
dt.put_u64("/device-tree/chosen", "dram-base", PHYS_BASE)
dt.put_u64("/device-tree/chosen", "dram-size", MEM_SIZE)
dt.put("/device-tree/chosen", "random-seed", os.urandom(256))
dt.put("/device-tree/chosen", "protected-data-access", bytes(4))
dt.put("/device-tree/chosen", "sepfw-load-at-boot", bytes(4))
nv_spec = NVRAMBootSpec(format="chrp-v2", bank_size=0x4000, bank_count=1, common_end=0x2000)
dt.put("/device-tree/chosen", "nvram-proxy-data", empty_bank(nv_spec))
dt.put("/device-tree/chosen", "nvram-bank-size", struct.pack("<I", 0x4000))
dt.put("/device-tree/chosen", "nvram-bank-count", struct.pack("<I", 1))
dt.put("/device-tree/chosen", "nvram-current-bank", struct.pack("<I", 0))
dt.put("/device-tree/chosen", "nvram-total-size", struct.pack("<I", 0x4000))
dt.set("/device-tree/memory", "reg", struct.pack("<QQ", PHYS_BASE, MEM_SIZE))

# Attach RAMDisk + TrustCache in /chosen/memory-map
dt.put("/device-tree/chosen/memory-map", "RAMDisk", struct.pack("<QQ", RD_PA, RD_SZ))
dt.put("/device-tree/chosen/memory-map", "TrustCache", struct.pack("<QQ", TC_PA, TC_SZ))

# Trim CPUs to 4 cores (matching Pi 5!)
for i in range(4, 32):
    p_cpu = f"/device-tree/cpus/cpu{i}"
    if p_cpu in dt.nodes:
        del dt.nodes[p_cpu]
        if p_cpu in dt.children.get("/device-tree/cpus", []):
            dt.children["/device-tree/cpus"].remove(p_cpu)
for i in range(4):
    p_cpu = f"/device-tree/cpus/cpu{i}"
    dt.set(p_cpu, "timebase-frequency", struct.pack("<Q", QEMU_FREQ))
    dt.set(p_cpu, "clock-frequency", struct.pack("<Q", QEMU_FREQ))
    dt.set(p_cpu, "fixed-frequency", struct.pack("<Q", QEMU_FREQ))
    dt.set(p_cpu, "state", b"running\x00" if i == 0 else b"waiting\x00")

# Remap /arm-io ranges to non-zero base 0x08000000
dt.set("/device-tree/arm-io", "ranges", struct.pack("<QQQ", 0, 0x08000000, 0x38000000))
dt.set("/device-tree/arm-io/uart0", "reg", struct.pack("<QQ", 0x01000000, 0x1000))
dt.set("/device-tree/arm-io/gic", "reg", struct.pack("<QQQQQQ", 0x0, 0x10000, 0xa0000, 0x400000, 0x80000, 0x10000))
dt.set("/device-tree/arm-io/pl031-rtc", "reg", struct.pack("<QQ", 0x01010000, 0x1000))
if "/device-tree/arm-io/pcie" in dt.children.get("/device-tree/arm-io", []):
    dt.children["/device-tree/arm-io"].remove("/device-tree/arm-io/pcie")
    del dt.nodes["/device-tree/arm-io/pcie"]

dt_blob = dt.serialize()
(WORK / "vma2_qemu.dt").write_bytes(dt_blob)
print(f"[DT] vma2_qemu.dt: {len(dt_blob)} B | TC={TC_PA:#x} ({TC_SZ} B) | RD={RD_PA:#x} ({RD_SZ>>20} MiB) | TOP_KD={TOP_KD:#x}")

# 3. Build macOS 27 boot_args struct
ba = bytearray(0x1000)
struct.pack_into("<HH", ba, 0, 2, 2)
struct.pack_into("<QQQQ", ba, 8, VIRT_BASE, PHYS_BASE, MEM_SIZE, TOP_KD)
dt_va = VIRT_BASE + (DT_PA - PHYS_BASE)
struct.pack_into("<Q", ba, 0x60, dt_va)
struct.pack_into("<I", ba, 0x68, len(dt_blob))
cmdline = b"debug=0x14e serial=3 -v -noprogressonce keepsyms=1 -vm_compressor_wk_sw rd=md0"
ba[0x6c:0x6c + len(cmdline)] = cmdline
struct.pack_into("<Q", ba, 0x470, 0)
struct.pack_into("<Q", ba, 0x478, MEM_SIZE)
(WORK / "vma2_boot_args.bin").write_bytes(ba)

# 4. Boot in QEMU virt (-cpu cortex-a76, EL2 virtualization=on, GICv3)
cmd = [
    "qemu-system-aarch64",
    "-M", "virt,virtualization=on,gic-version=3" + (",secure=on" if args.two_security_states else ""),
    "-cpu", "cortex-a76",
    "-smp", "4",
    "-m", "4G",
    "-display", "none", "-monitor", "none", "-serial", f"file:{args.serial}",
    "-kernel", str(WORK / "vma2_el2.bin"),
    "-device", f"loader,file={KC_IMG},addr={KC_PA:#x},force-raw=on",
    "-device", f"loader,file={WORK / 'vma2_qemu.dt'},addr={DT_PA:#x},force-raw=on",
    "-device", f"loader,file={WORK / 'vma2_boot_args.bin'},addr={BA_PA:#x},force-raw=on",
    "-device", f"loader,file={TC_IMG},addr={TC_PA:#x},force-raw=on",
    "-device", f"loader,file={RD_IMG},addr={RD_PA:#x},force-raw=on",
]
print(f"[QEMU] Booting; serial output goes to {args.serial}", flush=True)
try:
    sys.exit(subprocess.run(cmd, timeout=args.seconds).returncode)
except subprocess.TimeoutExpired:
    print(f"[QEMU] Stopped after {args.seconds} s")
