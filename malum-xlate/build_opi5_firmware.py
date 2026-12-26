#!/usr/bin/env python3
"""Build the Orange Pi 5 boot chain (DDR init, TF-A BL31, U-Boot) and a serial probe image, all at 115200 baud."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

SOURCE = Path(__file__).resolve().parent
PLATFORM = SOURCE / "rk3588"
WORK = Path(os.environ.get("MALUM_WORK_DIR", "build/work"))
BAUD = 115200
CROSS = "aarch64-linux-gnu-"

# Codeload archives: u-boot v2026.10, and the TF-A v2.16.0 archive that build_armstub.py pins.
UBOOT_REVISION = "5508406582f6f7120dce0c4b3059819a41788db2"
UBOOT_SHA256 = "9af5655e09851ece729f4bcdf36ab0c3617dbbbd2ea9f54afa3e1b01b1d589d9"
TFA_REVISION = "87cc230066271910096e025cf07376dba6c361d8"
TFA_SHA256 = "70d19ea79f677ea87b432b8954a3bbff8316776da927487eacde5e559e009008"
# TF-A's contrib/dtc submodule commit (dgibson/dtc), which the codeload archive of TF-A leaves out.
DTC_REVISION = "8f48565e5cfedc74d3f7512f1e0188e9d85dc1de"
DTC_SHA256 = "ff810e48bffc138fe2ff2e76e7bce0b6830046730ec16acefdd1549c31356a18"
# rockchip-linux/rkbin at this commit. DRAM init has no open source; its licence is rkbin's LICENSE.
RKBIN_REVISION = "3e288fe814e059dd06833495f845cab04ac20a5c"
DDR_BIN = "bin/rk35/rk3588_ddr_lp4_2112MHz_lp5_2400MHz_v1.24.bin"
DDR_TOOL = "tools/ddrbin_tool.py"
DDR_PARAMS = "tools/ddrbin_param.txt"
RKBIN_SHA256 = {
    DDR_BIN: "2853a0da7ab895af43d50615af73eccf0694115dd0202483ee1c93c9071a42c3",
    DDR_TOOL: "1edfd0cbfed0f7650523d03881822015ba1301bb412629d54b2fca892eea86a7",
    DDR_PARAMS: "3415639471f64a747d74c5c574d53b6341a531ddc3d61bb4daf9e7e88094114c",
}
# The RK3588 display drivers, which U-Boot v2026.10 lacks: these commits of github.com/OpenIPC/u-boot (pull request 249,
# GPL-2.0, ported from the mailing list and Linux v6.18), each saved from .../commit/<name> and applied in this order.
# rk3588/uboot-hdmi.patch adds the mode and the framebuffer handoff to them.
HDMI_PATCHES = {
    "d1f1077a9e19.patch": "b1965b87e43caecc7aa1adbf4203c39dad4809bcb5db693ee484b45ab7170b82",
    "d16bc146dd60.patch": "5699d052ab21b0951fd8e0e3b922041c5a735ca22e37104f874c8cc9ad5bff19",
    "ccb7597217b5.patch": "7fe370ebff6786bb9b6ae787d7e36a902128c3e093e904ce8ff7441021071032",
    "57882866c2da.patch": "5413f9e4685d55f8d6d181de2d66bb7f1547c4b57b00344d26714b4a4a8c7bc1",
    "c3fcfb578638.patch": "2ddb7c79b2735e0348d0ed1b4a61ed4b550eba29169473eba16f5b49d39eb9e3",
    "db176c413c46.patch": "f8eb2a2d0f7c0bc3cb81974c07bb5e9f9261d3da84880c754e16a146c48eebac",
    "7d9f850ebd0a.patch": "9f9250d0fb0d223f472f6be4ca7b7ecd1bd9c96c3a8d6d4c0f452d6e99ee9d0a",
}
SIZE_LIMIT = 128 * 1024 * 1024
# The image is written from sector 64 of the SD card, whose first partition may start at sector 18800.
FIRMWARE_LIMIT = (18800 - 64) * 512

FIRMWARE = "opi5-u-boot-rockchip.bin"
FIRMWARE_HDMI = "opi5-u-boot-hdmi-rockchip.bin"  # a second name, so the serial-only image stays for recovery
PROBE = "opi5-probe.img"


def read_pinned(path: Path, sha256: str) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(SIZE_LIMIT + 1)
    if len(data) > SIZE_LIMIT or hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError(f"{path} is not the pinned file (SHA-256 {sha256})")
    return data


def set_ddr_baud(params: str) -> str:
    """rkbin's parameter file with the UART baud rate filled in; an empty value keeps the blob's own."""
    lines = params.split("\n")
    wanted = [i for i, line in enumerate(lines) if line.rstrip("\r") == "uart baudrate="]
    if len(wanted) != 1:
        raise ValueError("Expected exactly one empty 'uart baudrate=' line in ddrbin_param.txt")
    lines[wanted[0]] = lines[wanted[0]].replace("=", f"={BAUD}")
    return "\n".join(lines)


def check_ddr_baud(readback: str) -> None:
    values = [line.partition("=")[2].strip() for line in readback.splitlines()
              if line.partition("=")[0].strip() == "uart baudrate"]
    if values != [str(BAUD)]:
        raise ValueError(f"DDR blob reports uart baudrate {values}, expected {BAUD}")


def run(*command: object, cwd: Path) -> None:
    subprocess.run([str(part) for part in command], cwd=cwd, check=True)


def extract(data: bytes, stage: Path) -> None:
    subprocess.run(["tar", "-xzf", "-", "-C", str(stage)], input=data, check=True)


def build_probe(output: Path) -> None:
    with tempfile.TemporaryDirectory() as temp:
        elf = Path(temp) / "probe.elf"
        run(CROSS + "gcc", "-nostdlib", "-static", "-Wl,--build-id=none", "-Wl,-Ttext=0", "-o", elf,
            PLATFORM / "probe.S", cwd=SOURCE)
        run(CROSS + "objcopy", "-O", "binary", "-j", ".text", elf, output.resolve(), cwd=SOURCE)


def build_tfa(data: bytes, dtc: bytes, stage: Path, jobs: int) -> Path:
    extract(data, stage)
    tree = stage / f"arm-trusted-firmware-{TFA_REVISION}"
    (tree / "contrib/dtc").mkdir(parents=True, exist_ok=True)
    subprocess.run(["tar", "-xzf", "-", "--strip-components=1", "-C", str(tree / "contrib/dtc")], input=dtc, check=True)
    run("patch", "-p1", "--fuzz=0", "--batch", "-i", PLATFORM / "tf-a-console.patch", cwd=tree)
    run("make", f"-j{jobs}", "PLAT=rk3588", f"CROSS_COMPILE={CROSS}", "bl31", cwd=tree)
    return tree / "build/rk3588/release/bl31/bl31.elf"


def build_ddr(rkbin: Path, stage: Path) -> Path:
    files = {name: read_pinned(rkbin / name, digest) for name, digest in RKBIN_SHA256.items()}
    for name, data in files.items():
        (stage / Path(name).name).write_bytes(data)
    blob = stage / Path(DDR_BIN).name
    params = stage / "params.txt"
    params.write_text(set_ddr_baud(files[DDR_PARAMS].decode("utf-8")), encoding="utf-8")
    tool = stage / Path(DDR_TOOL).name
    run(sys.executable, "-I", tool, "rk3588", params, blob, cwd=stage)
    readback = stage / "readback.txt"
    run(sys.executable, "-I", tool, "rk3588", "-g", readback, blob, cwd=stage)
    check_ddr_baud(readback.read_text(encoding="utf-8"))
    return blob


def add_hdmi(tree: Path, patches: Path, stage: Path) -> None:
    for name, digest in HDMI_PATCHES.items():
        copy = stage / name
        copy.write_bytes(read_pinned(patches / name, digest))  # apply the bytes that were checked
        run("patch", "-p1", "--fuzz=0", "--batch", "-i", copy, cwd=tree)
    run("patch", "-p1", "--fuzz=0", "--batch", "-i", PLATFORM / "uboot-hdmi.patch", cwd=tree)
    shutil.copyfile(PLATFORM / "uboot-hdmi.config", tree / "configs/malum-hdmi.config")


def build_uboot(data: bytes, stage: Path, bl31: Path, ddr: Path, jobs: int, hdmi: Path | None) -> Path:
    extract(data, stage)
    tree = stage / f"u-boot-{UBOOT_REVISION}"
    shutil.copyfile(PLATFORM / "uboot.config", tree / "configs/malum.config")
    fragments = [PLATFORM / "uboot.config"]
    if hdmi:
        add_hdmi(tree, hdmi, stage)
        fragments.append(PLATFORM / "uboot-hdmi.config")
    run("make", "orangepi-5-rk3588s_defconfig", "malum.config", *(["malum-hdmi.config"] if hdmi else []), cwd=tree)
    taken = (tree / ".config").read_text().splitlines()
    for fragment in fragments:
        for line in fragment.read_text().splitlines():
            if line.startswith("CONFIG_") and line not in taken:
                raise ValueError(f"U-Boot did not take {line}")
    run("make", f"-j{jobs}", f"CROSS_COMPILE={CROSS}", f"BL31={bl31}", f"ROCKCHIP_TPL={ddr}", cwd=tree)
    image = tree / "u-boot-rockchip.bin"
    if image.stat().st_size > FIRMWARE_LIMIT:
        raise ValueError(f"U-Boot image is {image.stat().st_size} bytes; the SD card has room for {FIRMWARE_LIMIT}")
    return image


def build(uboot: Path, tfa: Path, dtc: Path, rkbin: Path, output: Path, jobs: int, hdmi: Path | None = None) -> None:
    uboot_data = read_pinned(uboot, UBOOT_SHA256)
    tfa_data = read_pinned(tfa, TFA_SHA256)
    dtc_data = read_pinned(dtc, DTC_SHA256)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temp:
        stage = Path(temp).resolve()
        ddr = build_ddr(rkbin, stage)
        bl31 = build_tfa(tfa_data, dtc_data, stage, jobs)
        image = build_uboot(uboot_data, stage, bl31, ddr, jobs, hdmi.resolve() if hdmi else None)
        build_probe(stage / PROBE)
        image.replace(output / (FIRMWARE_HDMI if hdmi else FIRMWARE))
        (stage / PROBE).replace(output / PROBE)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uboot", type=Path, required=True, help=f"u-boot codeload tar.gz at {UBOOT_REVISION}")
    parser.add_argument("--tfa", type=Path, required=True, help=f"TF-A codeload tar.gz at {TFA_REVISION}")
    parser.add_argument("--dtc", type=Path, required=True, help=f"dtc codeload tar.gz at {DTC_REVISION}")
    parser.add_argument("--rkbin", type=Path, required=True, help=f"rkbin files at {RKBIN_REVISION}")
    parser.add_argument("--uboot-hdmi", type=Path, help="directory of the HDMI_PATCHES files: build U-Boot with HDMI")
    parser.add_argument("--out-dir", type=Path, default=WORK)
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    args = parser.parse_args()
    build(args.uboot, args.tfa, args.dtc, args.rkbin, args.out_dir, args.jobs, args.uboot_hdmi)
    print(f"Built {args.out_dir / (FIRMWARE_HDMI if args.uboot_hdmi else FIRMWARE)} and {args.out_dir / PROBE}")
