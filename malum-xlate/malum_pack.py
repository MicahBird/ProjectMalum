#!/usr/bin/env python3
"""Package Apple macOS 27.2.1 (26B131) vma2 + Pure-EL1 (e)/GICv2 shim + 4-Core EL2 Stub
into a bare-metal Raspberry Pi 5 (BCM2712) netbootable kernel_2712.img!

Memory layout on physical Raspberry Pi 5 (8 GB, clean upper RAM 0x40000000..0x1ffffffff):
  - 0x00080000 : Pi 5 EEPROM loads kernel_2712.img (~78 MiB, ends < 0x05000000)
  - 0x06000000 : VideoCore Property Mailbox request/response buffer (144 B)
  - 0x40080000 : vma2_el2_pi5.bin (9.6 KiB, HCR_EL2.VM=0 pure-EL1 boot stub)
  - 0x42FE4000 : PHYS_BASE & External TrustCache (23.3 KiB, < segLOWEST!)
  - 0x43004000 : vma2_arm64_e.img (81.67 MB static arm64e->v8.2 + 3.2 KiB EL1 (e)/GICv2 shim)
  - 0x48200000 : vma2_pi5.dt (Apple DeviceTree patched for BCM2712 GIC-400 + PL011 + 24 MHz)
  - 0x48280000 : vma2_boot_args.bin (populated with real HDMI framebuffer from VC Mailbox!)
  - 0x48400000 : Optional APFS Restore RAMDisk (if --ramdisk passed via initramfs @ 0x10000000)
  - top - 5 MiB: 1 MiB /pram panic log (in dram-size, not VM-managed), then the 4 MiB fallback framebuffer
"""
from __future__ import annotations

import argparse, hashlib, os, re, shutil, struct, subprocess, sys, tempfile, zlib
from pathlib import Path

if os.environ.get("MALUM_PROBES_DIR"): sys.path.insert(0, os.environ["MALUM_PROBES_DIR"])
from appledt import DeviceTree, Property
from board_bcm2712 import (CONSOLE_UART_PA, BA_PA, DT_PA, EL2_PA, INITRD_STAGE_PA, KC_PA, MBOX_BUF_PA, MEM_SIZE,
                           PHYS_BASE, RD_PA, STAGE1_BOARD_DATA, STAGE1_PUTS, STAGE_ADDR, TC_PA, VIRT_BASE,
                           FB_RESERVE, PANIC_SIZE, add_peripheral_nodes, describe_machine, framebuffer_asm,
                           set_pi5_timebase)
import clang_tools
import elflink
import radio_firmware
from build_armstub import NOTICES, STUB, verify_boot_files
from nvram import NVRAMBootSpec, empty_bank
from radio_firmware import WIFI_FW_PA, align64, load_bluetooth_hcd, load_wifi_firmware

SRC   = Path(__file__).resolve().parent
WORK  = Path(os.environ.get("MALUM_WORK_DIR", "build/work"))
DT_IN = Path(os.environ.get("MALUM_DOWNLOADS_DIR", "build/downloads/macos27-27.2.1-26B131")) / "DeviceTree.vma2macosap.bin"
KC_IMG = WORK / "vma2_arm64_e.img"
ROOT_MATCH_SYSTEM = (b"<dict><key>IOProviderClass</key><string>AppleAPFSVolume</string><key>IOPropertyMatch</key>"
                     b"<dict><key>Role</key><array><string>System</string></array></dict></dict>\x00")
TC_IMG = WORK / "ramdisk.trustcache.ext"
RD_IMG = WORK / "ramdisk_gpt.raw"



def add_apple_usb(dt: DeviceTree, layout: Path) -> DeviceTree:
    """The tree with the /arm-io/pcie bridge of an --apple-usb kernelcache (docs/APPLE-USB-STACK.md)."""
    sys.path.insert(0, str(SRC.parent / "malum-kext"))
    import apple_usb_dt

    frame_pa = apple_usb_dt.frame_phys(apple_usb_dt.layout_frame_va(layout), VIRT_BASE, PHYS_BASE)
    return DeviceTree(apple_usb_dt.add_usb_to_blob(dt.serialize(), frame_pa))


def drop_product_util(dt: DeviceTree) -> bool:
    """Remove /product/util, the Apple Virtual Platform util-storage region map; True if it was there.

    Only AppleVirtIOUtilStorageDevice uses it, and that matches a VirtIO device the Pi does not have.
    But AppleNVMe.framework reports panic-log access as soon as IODeviceTree:/product/util exists, so
    DumpPanic asks for the NVMe panic-log namespace service, which no driver publishes, and _os_crash()es
    on every launch (KeepAlive restarts it about every 2 min). Without the node it looks for a panic-log
    partition in IOMedia, finds none and carries on. Ported from Pectin (github.com/Cosmo/pectin, 967b21c).
    """
    path = "/device-tree/product/util"
    if path not in dt.nodes:
        return False
    dt.children["/device-tree/product"].remove(path)
    pending = [path]
    while pending:
        current = pending.pop()
        pending.extend(dt.children.pop(current, ()))
        del dt.nodes[current]
    return True


DEBUG_ACK_PS = 1_000_000_000_000  # 1 s


def set_debug_ack_timeout(dt: DeviceTree) -> None:
    """Set the DebuggerXCallEnter ack timeout to 1 s in /chosen/machine-timeouts.

    Timebase-unit machine timeouts are u64 picoseconds (XNU converts them with
    nanoseconds_to_absolutetime); the -scale factors are u32. vma2's /machine-timeouts has
    debug-ack-scale = 0, so debug_ack_timeout resolves to 0 and DebuggerXCallEnter() falls back to
    24,000,000 timebase ticks: 1 s at 24 MHz, but only 0.44 s if the timebase is 54 MHz. Setting 1 s
    explicitly keeps it at 1 s whatever the timebase. The /chosen scale replaces the base 0 rather
    than multiplying it, so both properties are needed. Ported from Pectin (github.com/Cosmo/pectin, 967b21c).
    """
    chosen, path = "/device-tree/chosen", "/device-tree/chosen/machine-timeouts"
    if path not in dt.nodes:
        dt.nodes[path] = {"name": Property("name", b"machine-timeouts\x00")}
        dt.children[chosen].append(path)
        dt.children[path] = []
    dt.set(path, "debug-ack", struct.pack("<Q", DEBUG_ACK_PS))
    dt.set(path, "debug-ack-scale", struct.pack("<I", 1))


def panic_region_layout(mem_size: int, fb_reserve: int = FB_RESERVE) -> tuple[int, int, int]:
    """Return (panic_pa, managed_mem, dram_size) for a persistent panic log at the top of RAM.

    The region sits the way iBoot places it on a Mac: inside DRAM as XNU sees it (/chosen dram-base ..
    dram-base + dram-size) but outside the range the VM manages (boot_args memSize, /memory reg). Both
    matter. pmap maps VM_WIMG_WCOMB as Normal non-cacheable only when is_dram_addr(pa) and as Device-GRE
    otherwise, and check_for_panic_log() bzero()s the region early in PE_create_console(), where a DC ZVA
    on Device memory takes an alignment fault before there is a console. Inside the managed range it
    would be handed out as free pages. So it is carved from the top of the managed range, directly below
    the fallback framebuffer, which stays outside dram-size as before. arm_init checks that dram-size
    equals boot_args memSizeActual, so memSizeActual covers the region too.
    Ported from Pectin (github.com/Cosmo/pectin, 967b21c).
    """
    fb_pa = PHYS_BASE + mem_size - fb_reserve
    panic_pa = fb_pa - PANIC_SIZE
    managed_mem = panic_pa - PHYS_BASE
    dram_size = managed_mem + PANIC_SIZE
    if panic_pa % 0x4000 or panic_pa <= RD_PA:
        raise ValueError(f"panic region {panic_pa:#x} is misaligned or overlaps the boot payloads")
    return panic_pa, managed_mem, dram_size


def set_panic_region(dt: DeviceTree, panic_pa: int) -> None:
    """Point /pram at the panic region and size it in /chosen.

    XNU's check_for_panic_log() maps /pram reg[0] (u64 PA) for /chosen embedded-panic-log-size (u32)
    bytes and points gPanicBase/panic_info at it. vma2's template has /pram reg = 0 and no size, so both
    stay NULL, debug_buf_size is 0 and SavePanicInfo() faults writing the header through panic_info
    (a nested abort and no panic log). Ported from Pectin (github.com/Cosmo/pectin, 967b21c).
    """
    dt.set("/device-tree/pram", "reg", struct.pack("<QQ", panic_pa, PANIC_SIZE))
    dt.set("/device-tree/chosen", "embedded-panic-log-size", struct.pack("<I", PANIC_SIZE))


SERIAL_ARG = b"serial=3"
NATIVE_IRQ_ARG = b"malum_native_irq=1"


def digit_patch_offset(cmdline: bytes, arg: bytes) -> int | None:
    """Offset in boot_args of the last digit of `arg`, which Stage-1 can turn into 0.

    Returns None when the command line does not hold that key exactly once, with that value.
    """
    words = cmdline.split()
    key = arg[: arg.index(b"=") + 1]
    if words.count(arg) != 1 or sum(w.startswith(key) for w in words) != 1:
        return None
    start = 0
    while True:
        i = cmdline.index(arg, start)
        before_ok = i == 0 or cmdline[i - 1 : i].isspace()
        after = i + len(arg)
        if before_ok and (after == len(cmdline) or cmdline[after : after + 1].isspace()):
            return 0x6C + after - 1
        start = i + 1


def quiet_patch_offset(cmdline: bytes) -> int | None:
    """The digit of the packer's serial=3, for BOOT/cmdline.txt's quiet. A serial= that the caller added
    through --extra-args wins: then there is nothing to patch."""
    return digit_patch_offset(cmdline, SERIAL_ARG)


def digit_patch_asm(bit: int, offset: int | None, name: str) -> str:
    """Stage-1 code that writes '0' over one boot_args digit when bit `bit` of malum_stage1_words() is set."""
    if offset is None:
        return ""
    return f"""    tbz     x15, #{bit}, {name}_done
    ldr     x0, ={hex(BA_PA + offset)}
    mov     w1, #0x30
    strb    w1, [x0]
    adr     x0, msg_{name}
    bl      puts
{name}_done:
"""


STAGE1_CONSOLE_C = SRC / "stage1_console.c"
STAGE1_RANDOM_C = SRC / "stage1_random.c"
STAGE1_CFLAGS = [
    "-Os", "-mstrict-align", "-mgeneral-regs-only", "-fno-pie", "-fno-stack-protector",
    "-fno-asynchronous-unwind-tables", "-fno-unwind-tables", "-fno-builtin", "-Wall", "-Wextra", "-Werror",
]
STAGE1_STACK = 0x400  # Stage-1 keeps at least this much of its 0x2000 slot free for the C call's stack


def build_stage1(asm: str, limit: int) -> bytes:
    """Assemble Stage-1 and link the firmware-bootargs reader (stage1_console.c) and the
    RNG200 seed mixer (stage1_random.c) behind it."""
    with tempfile.TemporaryDirectory() as td:
        s_file = Path(td) / "stage1.S"
        c_obj = Path(td) / "stage1_console.o"
        r_obj = Path(td) / "stage1_random.o"
        elf_file = Path(td) / "stage1.elf"
        bin_file = Path(td) / "stage1.bin"
        s_file.write_text(asm)
        script = ("ENTRY(_start) SECTIONS { . = 0x80000; .text : { *(.text.boot) *(.text*) *(.rodata*) } "
                  "/DISCARD/ : { *(.comment) *(.eh_frame*) } }")
        if clang_tools.enabled():
            c_flags = ["-ffreestanding", *STAGE1_CFLAGS]
            objects = clang_tools.compile_objects(Path(td), [s_file], ["-ffreestanding"])
            objects += clang_tools.compile_objects(Path(td), [STAGE1_CONSOLE_C, STAGE1_RANDOM_C], c_flags)
            return checked_stage1(clang_tools.text_only(elflink.link(objects, script), "stage 1"), limit)
        for src, obj in ((STAGE1_CONSOLE_C, c_obj), (STAGE1_RANDOM_C, r_obj)):
            subprocess.run(["aarch64-linux-gnu-gcc", "-ffreestanding", "-nostdlib", *STAGE1_CFLAGS, "-c",
                            str(src), "-o", str(obj)], check=True)
        ld_s1 = Path(td) / "s1.ld"
        ld_s1.write_text(script)
        subprocess.run([
            "aarch64-linux-gnu-gcc", "-ffreestanding", "-nostdlib",
            "-Wl,-T," + str(ld_s1), str(s_file), str(c_obj), str(r_obj), "-o", str(elf_file)
        ], check=True)
        subprocess.run(["aarch64-linux-gnu-objcopy", "-O", "binary", "-j", ".text", str(elf_file), str(bin_file)],
                       check=True)
        return checked_stage1(bin_file.read_bytes(), limit)


def checked_stage1(blob: bytes, limit: int) -> bytes:
    if len(blob) + STAGE1_STACK > limit:
        raise SystemExit(f"stage1 too large: {len(blob)} bytes + {STAGE1_STACK:#x} stack > {limit:#x}")
    return blob


def build_parser():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=WORK / "kernel_2712_macos27.img")
    ap.add_argument("--deploy-tftp", action="store_true", help="Deploy kernel to MALUM_TFTP_DIR with matching 24 MHz firmware already staged")
    ap.add_argument("--with-ramdisk", action="store_true", help="Stage 358 MiB APFS ramdisk via initramfs @ 0x10000000")
    ap.add_argument("--el2-ramdisk-check", action="store_true",
                    help="EL2 verifies the staged ramdisk copy at boot (diagnostic; off by default)")
    ap.add_argument("--cpus", type=int, default=4)
    ap.add_argument("--keep-rtc", action=argparse.BooleanOptionalAction, default=True,
                    help="Keep pl031-rtc mapped to BCM2712 SYS_TIMER (required by bsd_init)")
    ap.add_argument("--mem-gb", type=int, default=7, choices=[3, 7], help="3 GiB (safe) or 7 GiB (Pi 5 8 GB full RAM)")
    ap.add_argument("--trustcache", type=Path, default=None, help="Single raw or IM4P TrustCache file (default: WORK/ramdisk.trustcache.ext)")
    ap.add_argument("--trustcaches", default="", help="Comma-separated list of raw/IM4P TrustCache files to combine into a multi-module External TrustCache")
    ap.add_argument("--extra-bins", default="", help="Comma-separated list of ad-hoc signed Mach-O binaries whose CDHashes are injected into TrustCache v2 Module 0")
    ap.add_argument("--extra-cdhashes", default="", help="Comma-separated list of raw 40-hex-char SHA-256 CDHashes to inject into TrustCache v2 Module 0")
    ap.add_argument("--root-dev", default="",
                    help="BSD root device, e.g. disk0s3, or 'system' to match the APFS System-role volume")
    ap.add_argument("--console", choices=sorted(CONSOLE_UART_PA), default="rp1",
                    help="serial console: rp1 (GPIO14/15, default) or debug (J14 3-pin connector)")
    ap.add_argument("--wifi-firmware-dir", type=Path, default=None,
                    help="put this CYW43455 bin/txt/clm_blob set in the image; without it malum-install adds one")
    ap.add_argument("--allow-unpinned-wifi-firmware", action="store_true",
                    help="stage a CYW43455 set from --wifi-firmware-dir that does not match the pinned SHA-256s")
    ap.add_argument("--extra-args", default="malum_pi5=1", help="Extra XNU boot-args (default: malum_pi5=1)")
    ap.add_argument("--apple-usb-layout", type=Path, default=None,
                    help="apple_usb.json of a build_malum_kext.py --apple-usb kernelcache: add its PCIe bridge to the "
                         "device tree, and malum_usb=apple unless --extra-args sets malum_usb")
    ap.add_argument("--bt-hcd", type=Path, default=None,
                    help="put this BCM4345C0.hcd in the image; without it malum-install adds one")
    return ap


def main():
    args = build_parser().parse_args()
    if args.deploy_tftp:
        tftp = Path(os.environ.get("MALUM_TFTP_DIR", "build/tftp"))
        verify_boot_files(tftp, WORK)

    uart_pa = CONSOLE_UART_PA[args.console]
    mem_size = 0x1BC000000 if args.mem_gb == 7 else MEM_SIZE
    fb_width, fb_height, fb_stride, fb_reserve = 1024, 768, 4096, FB_RESERVE
    fb_fallback_pa = PHYS_BASE + mem_size - fb_reserve
    panic_pa, managed_mem, dram_size = panic_region_layout(mem_size, fb_reserve)

    # 1. Compile vma2_el2_pi5.bin with -DTARGET_PI5 (RP1 UART0 @ 0x1c00030000 + Aff1 PSCI)
    ld_script = SRC / "malum_el2.ld"
    el2_sources = [SRC / "malum_el2.S", SRC / "malum_el2.c"]
    el2_flags = [
        "-ffreestanding", "-nostdlib", "-Os", "-Wall", "-Wextra", "-Werror", "-mcpu=cortex-a76",
        "-DTARGET_PI5", f"-DMALUM_UART_BASE={uart_pa:#x}ULL",
        *(["-DMALUM_EL2_RAMDISK_CHECK"] if args.el2_ramdisk_check else []),
        # Rosetta 2's exec gate (docs/ROSETTA.md): on by default, MALUM_EL2_ROSETTA_AIDR=0 leaves it out.
        *(["-DMALUM_ROSETTA_AIDR"] if os.environ.get("MALUM_EL2_ROSETTA_AIDR", "1") != "0" else []),
    ]
    el2_bin = WORK / "vma2_el2_pi5.bin"
    if clang_tools.enabled():
        # EL2 doesn't save the kernel's FP registers, and with its MMU off an unaligned access faults.
        el2_flags += ["-mgeneral-regs-only", "-mstrict-align"]
        el2_bin.write_bytes(clang_tools.build(WORK / "el2", el2_sources, el2_flags, ld_script.read_text()).binary())
    else:
        el2_elf = str(WORK / "vma2_el2_pi5.elf")
        subprocess.run(["aarch64-linux-gnu-gcc", *el2_flags, "-Wl,-T," + str(ld_script), *map(str, el2_sources),
                        "-o", el2_elf], check=True)
        subprocess.run(["aarch64-linux-gnu-objcopy", "-O", "binary", el2_elf, str(el2_bin)], check=True)
    el2_blob = el2_bin.read_bytes()
    print(f"[PI5-M27] Built vma2_el2_pi5.bin: {len(el2_blob)} bytes")

    # 2. Patch Apple DeviceTree.vma2macosap.bin for REAL Raspberry Pi 5 (BCM2712)
    dt = DeviceTree(DT_IN.read_bytes())
    for line in dt.resolve_placeholders():
        print(f"[PI5-M27] DT placeholder {line}")

    def _unwrap_tc(raw_tc: bytes) -> bytes:
        if len(raw_tc) >= 4 and struct.unpack_from("<I", raw_tc, 0)[0] in (1, 2):
            return raw_tc
        if raw_tc[:1] == b"\x30":
            def _tlv(b, o):
                t = b[o]; o += 1; length = b[o]; o += 1
                if length & 0x80:
                    nb = length & 0x7f; length = int.from_bytes(b[o:o+nb], "big"); o += nb
                return t, o, o + length
            _, pos, end = _tlv(raw_tc, 0)
            elems = []
            while pos < end:
                t, vs, ve = _tlv(raw_tc, pos); elems.append((t, raw_tc[vs:ve])); pos = ve
            assert len(elems) >= 4 and elems[0][1] == b"IM4P" and elems[3][0] == 0x04
            return elems[3][1]
        return raw_tc

    def _macho_cdhashes(bin_path: Path) -> list:
        b = bin_path.read_bytes()
        magic = struct.unpack_from("<I", b, 0)[0]
        slices = []
        if magic in (0xBEBAFECA, 0xCAFEBABE):  # FAT_MAGIC (big-endian on disk)
            nfat = struct.unpack_from(">I", b, 4)[0]
            for i in range(nfat):
                _cpu, _sub, soff, ssz, _al = struct.unpack_from(">IIIII", b, 8 + i * 20)
                slices.append(b[soff : soff + ssz])
        elif magic == 0xFEEDFACF:
            slices.append(b)
        else:
            raise AssertionError(f"Not 64-bit LE or Fat Mach-O: {bin_path} (magic={magic:#x})")

        hashes = []
        for sb in slices:
            assert struct.unpack_from("<I", sb, 0)[0] == 0xFEEDFACF, f"Slice not 64-bit LE Mach-O: {bin_path}"
            ncmds = struct.unpack_from("<I", sb, 16)[0]
            off = 32
            cs_off = cs_sz = 0
            for _ in range(ncmds):
                cmd, cmdsz = struct.unpack_from("<II", sb, off)
                if cmd == 0x1D:  # LC_CODE_SIGNATURE
                    cs_off, cs_sz = struct.unpack_from("<II", sb, off + 8)
                    break
                off += cmdsz
            assert cs_off and cs_sz, f"No LC_CODE_SIGNATURE in {bin_path}"
            sb_magic, sb_len, sb_cnt = struct.unpack_from(">III", sb, cs_off)
            assert sb_magic == 0xFADE0CC0, f"Not CSMAGIC_EMBEDDED_SIGNATURE in {bin_path}"
            found = False
            for i in range(sb_cnt):
                btype, boff = struct.unpack_from(">II", sb, cs_off + 12 + i * 8)
                cd_pos = cs_off + boff
                cd_magic, cd_len = struct.unpack_from(">II", sb, cd_pos)
                if cd_magic == 0xFADE0C02:  # CSMAGIC_CODEDIRECTORY
                    hashes.append(hashlib.sha256(sb[cd_pos : cd_pos + cd_len]).digest()[:20])
                    found = True
                    break
            if not found:
                raise RuntimeError(f"No CodeDirectory found in {bin_path}")
        return hashes

    if args.trustcaches:
        mods = [_unwrap_tc(Path(p.strip()).read_bytes()) for p in args.trustcaches.split(",") if p.strip()]
        # Merge all TrustCache v2 entry tables into ONE sorted Module 0 so XNU loads 100%
        # of entries (XNU skips external module indices >= 2 as engineering trustcaches).
        versions = [struct.unpack_from("<I", m, 0)[0] if len(m) >= 24 else None for m in mods]
        print(f"[PI5-M27] TrustCache module versions: {versions}")
        if all(v in (1, 2) for v in versions):
            by_hash = {}
            base_uuid = mods[0][4:20]
            for m, ver in zip(mods, versions):
                cnt = struct.unpack_from("<I", m, 20)[0]
                esz = 24 if ver == 2 else 22  # v1 entry: cdhash[20], hash_type, flags
                assert len(m) == 24 + cnt * esz, f"Unexpected TCv{ver} size {len(m)} for {cnt} entries"
                for i in range(cnt):
                    ent = m[24 + i * esz : 24 + (i + 1) * esz]
                    cdhash = ent[:20]
                    if cdhash not in by_hash:
                        # Clear constraint_category (byte 22) so unsealed Macintosh HD binaries
                        # never hit AMFI Launch Constraint Violations while keeping platform trust.
                        by_hash[cdhash] = ent[:22] + b"\x00\x00"
            if args.extra_bins:
                for bp in [Path(x.strip()) for x in args.extra_bins.split(",") if x.strip()]:
                    for cdh in _macho_cdhashes(bp):
                        # TrustCache v2 entry: 20B cdhash + hash_type(2=SHA256) + flags(0) + constraint(0) + pad(0)
                        by_hash[cdh] = cdh + bytes([2, 0, 0, 0])
                        print(f"[PI5-M27] Added TrustCache CDHash for {bp.name}: {cdh.hex()}")
            if args.extra_cdhashes:
                for hx in [x.strip() for x in args.extra_cdhashes.split(",") if x.strip()]:
                    cdh = bytes.fromhex(hx)
                    assert len(cdh) == 20, f"Invalid 20-byte CDHash hex: {hx}"
                    by_hash[cdh] = cdh + bytes([2, 0, 0, 0])
                    print(f"[PI5-M27] Added raw TrustCache CDHash: {cdh.hex()}")
            # Spare entries that an add-on's installer swaps for its own hashes (addon_slot.h).
            for i in range(32):
                cdh = b"ADDON SPARE HASH" + struct.pack(">I", i)
                by_hash[cdh] = cdh + bytes([2, 0, 0, 0])
            sorted_entries = [by_hash[k] for k in sorted(by_hash.keys())]
            merged = struct.pack("<I", 2) + base_uuid + struct.pack("<I", len(sorted_entries)) + b"".join(sorted_entries)
            tc_blob = struct.pack("<II", 1, 8) + merged
            print(f"[PI5-M27] Merged {len(mods)} TrustCache files -> 1 module ({len(sorted_entries):,} entries, {len(tc_blob):,} B)")
        else:
            hdr_sz = 4 + 4 * len(mods)
            offs = []
            body = bytearray()
            for m in mods:
                while (hdr_sz + len(body)) % 16 != 0:
                    body.append(0)
                offs.append(hdr_sz + len(body))
                body.extend(m)
            tc_blob = struct.pack(f"<I{len(mods)}I", len(mods), *offs) + bytes(body)
            print(f"[PI5-M27] Packed {len(mods)} TrustCache modules ({len(tc_blob):,} B)")
    elif args.trustcache is not None:
        raw_tc = _unwrap_tc(args.trustcache.read_bytes())
        tc_blob = struct.pack("<II", 1, 8) + raw_tc if (len(raw_tc) >= 4 and struct.unpack_from("<I", raw_tc, 0)[0] in (1, 2)) else raw_tc
    else:
        tc_blob = TC_IMG.read_bytes()
    assert len(tc_blob) <= (KC_PA - TC_PA), f"TrustCache too large: {len(tc_blob)}"
    kc_blob = KC_IMG.read_bytes()
    rd_sz = RD_IMG.stat().st_size if args.with_ramdisk else 0
    top_kd = (((RD_PA + rd_sz) if rd_sz else (BA_PA + 0x10000)) + 0x3fffff) & ~0x3fffff
    if top_kd + 0x1000000 > panic_pa:
        raise SystemExit(f"Boot payloads end at {top_kd:#x}, too close to the panic region at {panic_pa:#x}")

    set_pi5_timebase(dt)
    dt.set("/device-tree", "platform-name", b"vma2macos\x00")
    dt.put_u64("/device-tree/chosen", "dram-base", PHYS_BASE)
    dt.put_u64("/device-tree/chosen", "dram-size", dram_size)
    # System Information > Memory reads /chosen "dram-type". Every BCM2712 Pi 5 ships LPDDR4X.
    dt.put("/device-tree/chosen", "dram-type", b"LPDDR4X\x00")
    dt.put("/device-tree/chosen", "random-seed", os.urandom(256))
    dt.put("/device-tree/chosen", "protected-data-access", bytes(4))
    dt.put("/device-tree/chosen", "sepfw-load-at-boot", bytes(4))
    set_debug_ack_timeout(dt)
    # Pi 5 has no Apple SEP / iBoot System Container (iSC): DELETE has-xart completely
    # (IOKit deserializes 4-byte DT props as non-NULL OSData even if 0x00000000!) so
    # apfs_boot_util (mount-phase-1) cleanly skips the iSC xART volume mount!
    dt.nodes.get("/device-tree/defaults", {}).pop("has-xart", None)
    dt.nodes.get("/device-tree/defaults", {}).pop("force-sep-nonce", None)
    dt.nodes.get("/device-tree/filesystems-props", {}).pop("isc_size", None)
    nv_spec = NVRAMBootSpec(format="chrp-v2", bank_size=0x4000, bank_count=1, common_end=0x2000)
    bank = empty_bank(nv_spec)
    dt.put("/device-tree/chosen", "nvram-proxy-data", bank)
    # macOS removes nvram-proxy-data once it has read it; the kext's NVRAM controller starts from this copy.
    dt.put("/device-tree/chosen", "malum-nvram-bank", bank)
    dt.put("/device-tree/chosen", "nvram-bank-size", struct.pack("<I", 0x4000))
    dt.put("/device-tree/chosen", "nvram-bank-count", struct.pack("<I", 1))
    dt.put("/device-tree/chosen", "nvram-current-bank", struct.pack("<I", 0))
    dt.put("/device-tree/chosen", "nvram-total-size", struct.pack("<I", 0x4000))
    dt.set("/device-tree/memory", "reg", struct.pack("<QQ", PHYS_BASE, managed_mem))
    set_panic_region(dt, panic_pa)
    print(f"[PI5-M27] DT: /pram reg={panic_pa:#x}+{PANIC_SIZE:#x} (top of DRAM, unmanaged), "
          f"dram-size=memSizeActual={dram_size:#x}, memSize={managed_mem:#x}")
    dt.put("/device-tree/chosen/memory-map", "TrustCache", struct.pack("<QQ", TC_PA, len(tc_blob)))
    dt.put("/device-tree/chosen/memory-map", "Framebuffer", struct.pack("<QQ", fb_fallback_pa, fb_reserve))

    if rd_sz:
        dt.put("/device-tree/chosen", "boot-ramdmg-size", struct.pack("<Q", rd_sz))
        dt.put("/device-tree/chosen", "boot-ramdmg-extents", struct.pack("<QQ", RD_PA, rd_sz))
        dt.put("/device-tree/chosen", "apfs-preboot-uuid", b"D10C5F4D-49C2-499F-96A2-16C7463AC473\x00")
    if args.root_dev == "system":
        # IOFindBSDRoot prefers this over rd=; APFS container numbering (iSC vs main) varies between boots
        dt.put("/device-tree/chosen", "root-matching", ROOT_MATCH_SYSTEM)

    describe_machine(dt, uart_pa, args.keep_rtc)
    if drop_product_util(dt):
        print("[PI5-M27] DT: dropped /product/util (no AVP util storage on Pi 5)")

    # Both radios are on by default and need firmware from outside the repo. Every image has the slot and the
    # descriptors, so malum-install can fill them later; all-zero descriptors tell the kext there is none.
    try:
        wifi_fw = load_wifi_firmware(args.wifi_firmware_dir, not args.allow_unpinned_wifi_firmware) \
            if args.wifi_firmware_dir is not None else None
        bt_fw = load_bluetooth_hcd(args.bt_hcd) if args.bt_hcd else None
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from None
    for label, firmware in (("Wi-Fi", wifi_fw), ("Bluetooth", bt_fw)):
        print(f"[PI5-M27] {label} firmware: " + (f"{len(firmware[0])} bytes, CRC32={zlib.crc32(firmware[0]):08x}"
                                                 if firmware else "none (malum-install can add it)"))
    add_peripheral_nodes(dt)

    # Stage-1 records the firmware FDT passed in x0 here: <u64 pa, u64 totalsize>, both 0 if
    # x0 held no valid FDT. Ported from Pectin (github.com/Cosmo/pectin, 60541f9) by Cosmo.
    dt.put("/device-tree/chosen", "firmware-fdt", bytes(16))
    if args.apple_usb_layout:
        dt = add_apple_usb(dt, args.apple_usb_layout)  # before the offsets below are taken
    dt_blob, dt_offs = dt.serialize_indexed()
    off_fdt, fdt_len = dt_offs["/device-tree/chosen/firmware-fdt"]
    if off_fdt % 4 or fdt_len != 16 or dt_blob[off_fdt : off_fdt + fdt_len] != bytes(16):
        raise ValueError("Invalid /chosen/firmware-fdt reservation in DeviceTree")
    off_seed, seed_len = dt_offs["/device-tree/chosen/random-seed"]
    if off_seed % 4 or not seed_len:
        raise ValueError("Invalid /chosen/random-seed in DeviceTree")
    radio_descs = [dt_offs["/device-tree/chosen/" + n] for n in ("pi5-wifi-firmware", "pi5-bluetooth-hcd")]
    if [size for _, size in radio_descs] != [radio_firmware.WIFI_DESC_BYTES, radio_firmware.HCD_DESC_BYTES]:
        raise ValueError("Invalid radio firmware descriptors in DeviceTree")
    (WORK / "vma2_pi5.dt").write_bytes(dt_blob)

    # 3. Build macOS 27 boot_args (4 KiB)
    ba = bytearray(0x1000)
    struct.pack_into("<HH", ba, 0, 2, 2)
    struct.pack_into("<QQQQ", ba, 8, VIRT_BASE, PHYS_BASE, managed_mem, top_kd)
    # Pre-populate 1024x768x32 fallback RAM framebuffer (display_bcm2712 upgrades to live VideoCore HDMI FB if plugged in)
    struct.pack_into("<6Q", ba, 40, fb_fallback_pa, 1, fb_stride, fb_width, fb_height, 32)
    dt_va = VIRT_BASE + (DT_PA - PHYS_BASE)
    struct.pack_into("<Q", ba, 0x60, dt_va)
    struct.pack_into("<I", ba, 0x68, len(dt_blob))
    # -engineering_sample_hide_status: stock XNU then reports hw.engineering_sample = 0 instead of 1 (the
    # vma2 /chosen says certificate-production-status 0). Only that sysctl reads it; Geekbench Browser
    # drops results from machines that report 1.
    parts = ["debug=0x14e", "serial=3", "-v", "-noprogressonce", "keepsyms=1", "-vm_compressor_wk_sw",
             "-engineering_sample_hide_status"]
    if args.cpus != 4:
        parts.append(f"cpus={args.cpus}")
    if args.extra_args and re.search(r"\bravyn_\w+=", args.extra_args):  # pre-rename boot-args
        args.extra_args = re.sub(r"\bravyn_(?=\w+=)", "malum_", args.extra_args)  # pre-rename boot-args
        print(f"[PI5-M27] boot-args are called malum_* now, using: {args.extra_args}")
    if args.extra_args:
        parts.append(args.extra_args.strip())
    if args.apple_usb_layout and "malum_usb=" not in (args.extra_args or ""):
        parts.append("malum_usb=apple")
    if "malum_native_irq=" not in (args.extra_args or ""):
        parts.append(NATIVE_IRQ_ARG.decode())  # EL2 reads it; BOOT/cmdline.txt can turn it into 0
    if args.root_dev and args.root_dev != "system":
        parts.append(f"rd={args.root_dev}")
    elif rd_sz:
        parts.append("rd=disk1s1 -s")
    cmdline = " ".join(parts).encode()
    # boot_args.CommandLine is char[BOOT_LINE_LENGTH=1024] at 0x6c; 0x470 onward are later fields.
    if len(cmdline) > 1023:
        raise SystemExit(f"boot-args are {len(cmdline)} bytes; XNU's CommandLine holds at most 1023 + NUL")
    ba[0x6c:0x6c + len(cmdline)] = cmdline
    quiet_off = quiet_patch_offset(cmdline)
    if quiet_off is None:
        print("[PI5-M27] --extra-args sets serial=; Stage-1 will not apply cmdline.txt quiet")
    struct.pack_into("<Q", ba, 0x470, 0)
    struct.pack_into("<Q", ba, 0x478, dram_size)  # memSizeActual must equal /chosen dram-size

    # 4. Pack Stage-1 ARM64 Linux Image header + payloads into kernel_2712.img
    stage1_sz = 0x2000
    el2_off = stage1_sz
    tc_off  = el2_off + align64(len(el2_blob))
    dt_off  = tc_off  + align64(len(tc_blob))
    ba_off  = dt_off  + align64(len(dt_blob))
    kc_off  = ba_off  + align64(len(ba))
    radio_off = kc_off + align64(len(kc_blob)) + radio_firmware.HEADER_BYTES
    total_sz = radio_off + radio_firmware.SLOT_BYTES
    assert STAGE_ADDR + total_sz < MBOX_BUF_PA, f"Image overlaps MBOX_BUF_PA: {hex(STAGE_ADDR + total_sz)}"
    # BOOT/cmdline.txt said quiet: boot_args serial=3 -> serial=0 (no XNU serial console).
    # It said malum_native_irq=0: malum_native_irq=1 -> 0, so EL2 relays interrupts.
    words_asm = digit_patch_asm(0, quiet_off, "quiet") + digit_patch_asm(
        1, digit_patch_offset(cmdline, NATIVE_IRQ_ARG), "relay")

    asm = f"""
.section .text.boot, "ax"
.global _start
_start:
    b       real_start
    .word   0
    .quad   0x80000
    .quad   {hex(total_sz)}
    .quad   0x0a
    .quad   0, 0, 0
    .ascii  "ARM\\x64"
    .word   0

real_start:
    mov     x17, x0                     /* save Pi firmware FDT pointer (Linux arm64 boot ABI) */
    mov     x15, #0                     /* malum_stage1_words() of the firmware bootargs */
    msr     daifset, #0xf
    ldr     x20, ={hex(uart_pa)}
    adr     x0, msg_banner
    bl      puts

    /* Copy vma2_el2_pi5.bin -> {hex(EL2_PA)} */
    adr     x10, _start
    ldr     x11, ={hex(el2_off)}
    add     x0, x10, x11
    ldr     x1, ={hex(EL2_PA)}
    ldr     x2, ={hex(align64(len(el2_blob)))}
    bl      copy64

    /* Copy TrustCache -> {hex(TC_PA)} */
    adr     x10, _start
    ldr     x11, ={hex(tc_off)}
    add     x0, x10, x11
    ldr     x1, ={hex(TC_PA)}
    ldr     x2, ={hex(align64(len(tc_blob)))}
    bl      copy64

    /* Copy the Wi-Fi and Bluetooth firmware slot -> {hex(WIFI_FW_PA)} */
    adr     x10, _start
    ldr     x11, ={hex(radio_off)}
    add     x0, x10, x11
    ldr     x1, ={hex(WIFI_FW_PA)}
    ldr     x2, ={hex(radio_firmware.SLOT_BYTES)}
    bl      copy64

    /* Copy DeviceTree -> {hex(DT_PA)} */
    adr     x10, _start
    ldr     x11, ={hex(dt_off)}
    add     x0, x10, x11
    ldr     x1, ={hex(DT_PA)}
    ldr     x2, ={hex(align64(len(dt_blob)))}
    bl      copy64

    /* Record firmware FDT <pa, totalsize> into /chosen/firmware-fdt if valid and below EL2_PA.
     * MMU is off: aligned 32-bit accesses only. */
    ldr     x9, ={hex(DT_PA)}
    ldr     x1, ={hex(off_fdt)}
    add     x9, x9, x1
    cbz     x17, fdt_none
    tst     x17, #7
    b.ne    fdt_none
    ldr     x2, ={hex(EL2_PA)}
    cmp     x17, x2
    b.hs    fdt_none
    ldr     w3, [x17, #0]
    ldr     w4, =0xedfe0dd0             /* 0xd00dfeed big-endian */
    cmp     w3, w4
    b.ne    fdt_none
    ldr     w5, [x17, #4]
    rev     w5, w5                      /* totalsize */
    cmp     w5, #0x28
    b.lo    fdt_none
    mov     w6, #0x100000
    cmp     w5, w6
    b.hi    fdt_none
    add     x6, x17, w5, uxtw
    cmp     x6, x2
    b.hi    fdt_none
    str     w17, [x9, #0]
    lsr     x7, x17, #32
    str     w7, [x9, #4]
    str     w5, [x9, #8]
    str     wzr, [x9, #12]
    /* Which words Malum knows does /chosen/bootargs (BOOT/cmdline.txt) hold? The C reader needs a
     * stack: use the free top of this 0x2000-byte Stage-1 slot. */
    adr     x0, _start
    add     x0, x0, #{hex(stage1_sz)}
    mov     sp, x0
    mov     x0, x17
    uxtw    x1, w5
    bl      malum_stage1_words
    mov     x15, x0
    adr     x0, msg_fdt_ok
    bl      puts
    b       fdt_done
fdt_none:
    adr     x0, msg_fdt_none
    bl      puts
fdt_done:

    /* Mix the RNG200's numbers into /chosen/random-seed, which the copy above placed at
     * DT_PA. Both paths (firmware FDT or none) meet here, so the stack is set the way the
     * reader's call sets it, and x15, x17 and x20 are saved across the call. The packed
     * seed stays the floor: the mixer only XORs into it. */
    adr     x0, _start
    add     x0, x0, #{hex(stage1_sz)}
    mov     sp, x0
    sub     sp, sp, #32
    stp     x15, x17, [sp]
    str     x20, [sp, #16]
    ldr     x0, ={hex(DT_PA + off_seed)}
    ldr     x1, ={hex(seed_len)}
    bl      malum_stage1_random
    ldp     x15, x17, [sp]
    ldr     x20, [sp, #16]
    add     sp, sp, #32
    cbz     w0, seed_packed
    adr     x0, msg_seed_hw
    b       seed_said
seed_packed:
    adr     x0, msg_seed_packed
seed_said:
    bl      puts

    /* Copy boot_args -> {hex(BA_PA)} */
    adr     x10, _start
    ldr     x11, ={hex(ba_off)}
    add     x0, x10, x11
    ldr     x1, ={hex(BA_PA)}
    ldr     x2, ={hex(align64(len(ba)))}
    bl      copy64
{words_asm}
    /* Copy vma2_arm64_e.img (81.67 MB) -> {hex(KC_PA)} */
    adr     x0, msg_copy_kc
    bl      puts
    adr     x10, _start
    ldr     x11, ={hex(kc_off)}
    add     x0, x10, x11
    ldr     x1, ={hex(KC_PA)}
    ldr     x2, ={hex(align64(len(kc_blob)))}
    bl      copy64

    /* Optional: copy 358 MiB initramfs -> {hex(RD_PA)} */
    ldr     x2, ={hex(align64(rd_sz))}
    cbz     x2, skip_rd
    adr     x0, msg_copy_rd
    bl      puts
    ldr     x0, ={hex(INITRD_STAGE_PA)}
    ldr     x1, ={hex(RD_PA)}
    ldr     x2, ={hex(align64(rd_sz))}  /* puts clobbers x2 */
    bl      copy64
skip_rd:

{framebuffer_asm(BA_PA)}    /* Clean D-cache to PoC over EL2 stub + kernel + DT + boot_args */
    adr     x0, msg_jump
    bl      puts
    ldr     x0, ={hex(EL2_PA)}
    ldr     x1, ={hex(EL2_PA + 0x10000)}
fl_el2:
    dc      cvac, x0
    add     x0, x0, #64
    cmp     x0, x1
    b.lo    fl_el2

    ldr     x0, ={hex(WIFI_FW_PA)}
    ldr     x1, ={hex(radio_firmware.RADIO_FW_LIMIT)}
fl_radio:
    dc      cvac, x0
    add     x0, x0, #64
    cmp     x0, x1
    b.lo    fl_radio

    ldr     x0, ={hex(PHYS_BASE)}
    ldr     x1, ={hex(top_kd)}
fl_kc:
    dc      cvac, x0
    add     x0, x0, #64
    cmp     x0, x1
    b.lo    fl_kc
    dsb     sy
    ic      iallu
    dsb     sy
    isb

    /* Jump into vma2_el2_pi5.bin at EL2! */
    ldr     x1, ={hex(EL2_PA)}
    br      x1

copy64:
    cbz     x2, copy_done
copy_loop:
    ldp     x3, x4, [x0], #16
    ldp     x5, x6, [x0], #16
    stp     x3, x4, [x1], #16
    stp     x5, x6, [x1], #16
    ldp     x3, x4, [x0], #16
    ldp     x5, x6, [x0], #16
    stp     x3, x4, [x1], #16
    stp     x5, x6, [x1], #16
    subs    x2, x2, #64
    b.hi    copy_loop
copy_done:
    ret

{STAGE1_PUTS}
{STAGE1_BOARD_DATA}msg_banner:  .asciz "\\r\\n[PI5-SILICON-M27] Stage-1 Relocator Online on BCM2712!\\r\\n"
msg_copy_kc: .asciz "[PI5-SILICON-M27] Relocating Apple macOS 27.2.1 (26B131) vma2 (81.67 MB) -> 0x43004000...\\r\\n"
msg_copy_rd: .asciz "[PI5-SILICON-M27] Relocating APFS Restore RAMDisk (358 MiB) -> 0x48400000...\\r\\n"
msg_fdt_ok:  .asciz "[PI5-SILICON-M27] Firmware FDT recorded in /chosen/firmware-fdt\\r\\n"
msg_fdt_none: .asciz "[PI5-SILICON-M27] No firmware FDT in x0 (leaving /chosen/firmware-fdt empty)\\r\\n"
msg_seed_hw:     .asciz "[PI5-SILICON-M27] RNG200 numbers mixed into /chosen/random-seed\\r\\n"
msg_seed_packed: .asciz "[PI5-SILICON-M27] RNG200 gave no good block: /chosen/random-seed keeps the packed seed\\r\\n"
msg_fb_ok:   .asciz "[PI5-SILICON-M27] VideoCore HDMI 1024x768x32 Framebuffer Active!\\r\\n"
msg_jump:    .asciz "[PI5-SILICON-M27] Flushing caches & jumping to Pure-EL1 EL2 Stub @ 0x40080000...\\r\\n"
msg_relay:   .asciz "[PI5-SILICON-M27] cmdline.txt says malum_native_irq=0: EL2 relays interrupts\\r\\n"
msg_quiet:   .asciz "[PI5-SILICON-M27] cmdline.txt says quiet: XNU serial console off (serial=0)\\r\\n"
.balign 4
"""

    stage1_blob = build_stage1(asm, stage1_sz)

    out = bytearray(total_sz)
    out[0:len(stage1_blob)] = stage1_blob
    out[el2_off:el2_off + len(el2_blob)] = el2_blob
    out[tc_off:tc_off + len(tc_blob)] = tc_blob
    out[dt_off:dt_off + len(dt_blob)] = dt_blob
    out[ba_off:ba_off + len(ba)] = ba
    out[kc_off:kc_off + len(kc_blob)] = kc_blob
    out[radio_off - radio_firmware.HEADER_BYTES:radio_off] = radio_firmware.slot_header(
        radio_off, *(dt_off + off for off, _ in radio_descs))
    out = radio_firmware.embed(out, wifi_fw, bt_fw)
    args.out.write_bytes(out)
    print(f"[PI5-M27] Packed {args.out} ({len(out) / (1024*1024):.2f} MiB) | MEM={mem_size >> 30} GiB | RD={rd_sz >> 20} MiB")
    print(f"[PI5-M27] Boot requires armstub={STUB} in config.txt. Install {STUB} and {NOTICES} at the boot root.")

    if args.deploy_tftp:
        bak = tftp / "kernel_2712.bigsur.img"
        if not bak.exists() and (tftp / "kernel_2712.img").exists():
            shutil.copy2(tftp / "kernel_2712.img", bak)
            print(f"[BACKUP] Saved Big Sur kernel -> {bak}")
        cfg_bak = tftp / "config.bigsur.txt"
        if not cfg_bak.exists() and (tftp / "config.txt").exists():
            shutil.copy2(tftp / "config.txt", cfg_bak)
            print(f"[BACKUP] Saved Big Sur config -> {cfg_bak}")
        shutil.copy2(args.out, tftp / "kernel_2712.img")
        print(f"[DEPLOY] Deployed macOS 27.2.1 -> {tftp / 'kernel_2712.img'}")

if __name__ == "__main__":
    main()
