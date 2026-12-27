# Orange Pi 5 (RK3588S)

Experimental. **macOS does not boot on the Orange Pi 5 yet.** This directory covers a bootloader that can be read over
a 115200 baud serial adapter, a probe that reports what the later stages depend on, and a
[first kernel image](#kernel-image) that boots XNU as far as looking for a root device.

## Build

`build_opi5_firmware.py` takes these pinned inputs and checks each SHA-256 before using it:

| Input | Source |
|---|---|
| `--uboot` | `https://codeload.github.com/u-boot/u-boot/tar.gz/5508406582f6f7120dce0c4b3059819a41788db2` (v2026.10) |
| `--tfa` | `https://codeload.github.com/ARM-software/arm-trusted-firmware/tar.gz/87cc230066271910096e025cf07376dba6c361d8` (v2.16.0, the Pi 5 armstub's archive) |
| `--dtc` | `https://codeload.github.com/dgibson/dtc/tar.gz/8f48565e5cfedc74d3f7512f1e0188e9d85dc1de` (TF-A's submodule) |
| `--rkbin` | a directory with `bin/rk35/rk3588_ddr_lp4_2112MHz_lp5_2400MHz_v1.24.bin`, `tools/ddrbin_tool.py` and `tools/ddrbin_param.txt` from [rockchip-linux/rkbin](https://github.com/rockchip-linux/rkbin) `3e288fe814e059dd06833495f845cab04ac20a5c` |

```sh
python3 malum-xlate/build_opi5_firmware.py --uboot uboot.tar.gz --tfa tfa.tar.gz --dtc dtc.tar.gz --rkbin rkbin/
```

### HDMI

`--uboot-hdmi <dir>` also builds U-Boot's display support and writes `opi5-u-boot-hdmi-rockchip.bin` instead. U-Boot
v2026.10 has no RK3588 display driver, so the directory holds seven commits of
[OpenIPC/u-boot pull request 249](https://github.com/OpenIPC/u-boot/pull/249), each saved from
`https://github.com/OpenIPC/u-boot/commit/<name>` under the names in `HDMI_PATCHES`, which pins their SHA-256.
`uboot-hdmi.patch` adds what they lack here: a mode (fixed 1920x1080 at 60 Hz; no EDID is read) and a
`simple-framebuffer` node in the device tree given to the kernel, and it leaves the display running when the kernel
starts. The EL2 stub copies that node's framebuffer into
XNU's `boot_args`, so XNU can draw on HDMI. Its console goes there with boot-arg `serial=0`
(`pack_opi5.py --boot-args`); the default `serial=3` keeps it on the UART. Its authors had not run the RK3588 code on hardware, and it has
not run here yet either.

It needs `aarch64-linux-gnu-gcc`, `make`, `bison`, `flex`, `swig`, `bc`, `dtc`, the OpenSSL, GnuTLS and libuuid headers,
and Python's development headers, `setuptools` and `pyelftools`. Ubuntu 24.04 packages all of them.

The output in `build/work` is `opi5-u-boot-rockchip.bin` and `opi5-probe.img`. DRAM initialisation is Rockchip's
binary under [rkbin's licence](https://github.com/rockchip-linux/rkbin/blob/3e288fe814e059dd06833495f845cab04ac20a5c/LICENSE);
it is fetched by you and never committed here.

## Why 115200

The vendor chain runs at 1,500,000 baud. The script sets 115200 in all three places that print: the DDR blob (with
`ddrbin_tool.py`, then reads it back), TF-A (`tf-a-console.patch`; SPL passes BL31 no device tree to take a rate
from) and U-Boot (`uboot.config`). 921600 can't be divided accurately from UART2's 24 MHz clock.

## Interrupt controller security

The GIC-600 keeps two security states, so the OS owns only non-secure Group 1 interrupts, which arrive as IRQ;
Group 0, which arrives as FIQ, stays with the secure world. TF-A can't change this here: on the board (`GICD_IIDR`
`0x0201743b`), a diagnostic BL31 wrote `GICD_CTLR.DS` at EL3 before and after distributor setup, with all groups off,
and it read back as 0 each time. Don't retry that.

The EL1 shim handles it instead. vma2 already takes SGIs and device interrupts as Group 1, so only the virtual timer
moves: it is served inside AppleARMGICv3's `ICC_IAR1_EL1` read, and from `sleh_irq` before that driver exists.
In QEMU (`boot_vma2_qemu.py --two-security-states`, which reports the same `GICD_CTLR` as the board) the kernel reaches
running its restore ramdisk on four cores, and hangs without this. The [kernel image](#kernel-image) has run with it on the
board, on one core.

## Install on the SD card

The image goes to sector 64 and ends below sector 18,800 (9.2 MiB). If an OS is on the card, its first partition must
start above that, or this overwrites it. On the Pi under Linux:

```sh
cat /sys/block/mmcblk0/mmcblk0p1/start          # must be 18800 or more; stop if it isn't
dd if=/dev/mmcblk0 of=sd-boot-backup.bin bs=1M count=16   # copy this file off the card
dd if=opi5-u-boot-rockchip.bin of=/dev/mmcblk0 bs=512 seek=64 conv=fsync
cp opi5-probe.img /root/
```

A blank card can be written the same way from a Mac (`of=/dev/rdiskN`; check `diskutil list` first, a wrong number
erases another disk).

A card that already boots this chain can be updated at U-Boot's prompt, after `dhcp` as in
[Load over Ethernet](#load-over-ethernet). The count is the file size in 512-byte blocks, rounded up, and must not
exceed `0x4930`, which would reach sector 18,800:

```text
tftpboot ${kernel_addr_r} opi5-u-boot-rockchip.bin
mmc dev 0
mmc write ${kernel_addr_r} 0x40 <count>
```

The BootROM tries SPI flash before the SD card. This needs the SPI flash to hold no bootloader. A board that does not
boot from a bad card starts normally again once the card is rewritten; MASKROM mode with `rkdeveloptool` is the
fallback.

## Run the probe

Connect the adapter to the three-pin debug UART (115200 8N1), power on, press a key to stop U-Boot's countdown, then:

```text
load mmc 0:1 ${kernel_addr_r} /root/opi5-probe.img
booti ${kernel_addr_r} - ${fdtcontroladdr}
```

`mmc list` gives the card's number if `0:1` is not found. The probe prints and then waits; power off afterwards.

On an Orange Pi 5 with 16 GB, with this chain on the SD card, DDR init, TF-A and U-Boot printed at 115200 and the
probe reported EL2, `MIDR_EL1=0x412fd050` (A55), `MPIDR_EL1=0x81000000`, `CNTFRQ_EL0=0x16e3600` (24 MHz),
`ID_AA64MMFR0=0x101122` (16 KiB granule), `ID_AA64PFR0=0x11112222` (GICv3 registers) and `GICD_CTLR=0x10` (`DS=0`).
The same image loaded over TFTP from a Mac and ran with the same output.

## Load over Ethernet

This saves rewriting the card for each new image. On a Mac, copy the image to `/private/tftpboot/` and start the
server with `sudo launchctl load -w /System/Library/LaunchDaemons/tftp.plist` (`unload -w` stops it). At U-Boot's
prompt:

```text
setenv autoload no
dhcp
setenv serverip <server address>
tftpboot ${kernel_addr_r} opi5-probe.img
booti ${kernel_addr_r} - ${fdtcontroladdr}
```

## Run a board test unattended

`scripts/opi5_test.sh <test-name> <seconds>` runs on the Mac that holds the serial adapter. It copies `build/work` to
`homelab:/srv/tftp` (`TFTP_DEST`), opens the console at 115200 in a `screen` session, stops U-Boot, types the lines of
`my_logs/<test-name>/commands.txt` and repeats each `tftpboot` until data arrives. It then leaves the last command,
normally `booti`, running for `<seconds>`. Power on or reset the board when it asks. The log is
`my_logs/<test-name>/screenlog.0`; the script's header lists the other settings. `my_logs/` is not committed, because
the commands and logs hold local addresses.

## NVMe

`build_malum_kext.py --board rk3588` adds the NVMe driver to `vma2_arm64_e.img`; run it after step 2 and before
`pack_opi5.py`, which passes `malum_rk3588=1`. The driver is the Pi 5's (`nvme_bcm2712.cpp`) with
`nvme_port_rk3588.hpp` for this board's PCIe controller. It takes over the link and addresses U-Boot set up, so
U-Boot must run `pci enum` before `booti`; without it the driver reports the link down and leaves the controller
alone. Completions are polled, and a drive can't be chosen as the root device yet.

On the board, with a 256 GB DRAM-less drive (1987:5019), the driver came up at Gen2 x1 with a 64 MiB host memory
buffer and SMART, macOS listed the drive as `disk0`, and the restore environment reached `enable_usb` as before. The
drive was blank, so no file system has been read or written through the driver on this board.

## Root from the NVMe drive

`--root-system` makes a kernel that roots from the System volume of an installed macOS on the drive. It needs the
NVMe step above and all of the IPSW's trust caches:

```sh
python3 malum-xlate/pack_opi5.py --root-system --trustcache build/macos27-rootfs/*.trustcache \
  --out build/work/opi5-root.img
```

The disk itself is the image `malum-install --out` builds on a Mac, written to the drive with `dd`. Its boot
partition and account setup are the Pi's; only the APFS volumes are of use here.

On the board, with a `--no-metal-bundle` image, macOS mounted the System, Data and other volumes, `launchd` finished
early boot and started system services, with no panic or NVMe error. It created an Update volume, so writes work.
There is no network, USB or display driver yet, so nothing can log in. `mobileactivationd` crashed repeatedly, which
[is expected without an NVRAM controller](../../docs/DAEMON-DIET.md#labels-launchd-wont-disable).

## NVRAM

The same kext step adds the Pi's NVRAM controller, which `mobileactivationd` needs. On the board it registered and
`mobileactivationd` stopped crashing. Variables last until the next restart unless the startup disk's boot partition
has `PI5NVRAM.BIN`, which [`malum-install` doesn't create](../../docs/INSTALL.md#nvram). Saving to that file has not
been run on this board, and this board has no halt hook yet, so only what the 5 s save thread has written would
survive a restart.

## Ethernet

The same kext step adds a driver for the board's MAC (`eth_rk3588_gmac.cpp`). It relies on U-Boot having used the
network before `booti`: pins, clock sources, RGMII delays and the PHY's negotiation are U-Boot's, and the driver
only releases the MAC from the reset U-Boot leaves it in. The MAC address is the one U-Boot puts in its device tree;
the EL2 stub saves that tree's address for the kext. It is polled, copies every frame and offers macOS no offloads,
so it is far from the port's full speed.

On the board the link came up at 1000 Mbps full duplex, macOS took an address by DHCP and SSH worked, with eight
cores and the drive's volumes visible. No frame was dropped in that short session. Throughput, data integrity under
load and replugging the cable have not been tested.

Copying 512 MB over SSH in that state gave only 2.7 MB/s to the board and 5 MB/s from it, with the data intact, and
the MAC's status showed that it had run out of receive buffers. The driver has since got a longer ring and a
real-time worker thread; the same copies then ran at 3.3 and 5.4 MB/s, so the ring was not the main limit.

U-Boot leaves the cores far below speed: the A55 at 450 MHz (their 900 MHz PLL divided by two) and, by its clock
registers, the A76 on the 24 MHz crystal divided by two. The EL2 stub runs the A55 at 900 MHz, the shared L3 from
the same PLL, and the A76 at 1200 MHz before it starts them ([`rk3588_clocks.h`](../rk3588_clocks.h)), without
changing a voltage. On a board the A55 then measured 899 MHz and the A76 1199 and 1200 MHz. Nothing watches the
temperature.

With those clocks, hashing a 512 MB file with `shasum -a 256` took 8.4 s of user CPU time (44 s before), and `scp`
of 512 MB ran at 12.7 MB/s to the board and 52.4 MB/s from it, intact both ways; the driver dropped 136 frames it
was given to send, over the whole session. A sustained load test on all cores has not been run. The boot-arg
`malum_trapstat=1` makes the [trap census](../../malum-kext/README.md) report on the console.

SSH needs an image built with `malum-install ... --ssh-key <public key>`.

## Kernel image

`pack_opi5.py` packs XNU for all eight cores, with no drivers unless the NVMe step above ran, optionally with the IPSW's restore ramdisk. `--cpus N`
takes only the first N: 1 to 4 are Cortex-A55, 5 to 8 add the A76s. Make `vma2_arm64_e.img` with
steps 1 and 2 of [Build and boot](../README.md) (not the Pi 5 drivers of step 3), then:

```sh
python3 malum-xlate/pack_opi5.py --trustcache build/macos27-rootfs/<ramdisk>.trustcache \
  --ramdisk build/work/ramdisk_gpt.raw
```

`extract_ipsw.py --ramdisk` writes that ramdisk. With it the image is about 490 MiB; leave `--ramdisk` out for an
image of about 130 MiB that stops at XNU's wait for a root device.

Copy `build/work/opi5-kernel.img` to the TFTP server and, at U-Boot's prompt, after the settings in
[Load over Ethernet](#load-over-ethernet):

```text
tftpboot 0x40000000 opi5-kernel.img
booti 0x40000000 - ${fdtcontroladdr}
```

The image must be loaded at `0x40000000`: it is flat, and each part is already at the address it runs from. Both images have run on the
board with one A55 core, loaded over TFTP, and the ramdisk image with all eight: XNU, which panics if a core does not
come up, reached the restore environment. Nothing has loaded the cores there. Without a ramdisk, XNU's log stops at `Waiting on … IOMedia`. With it, the restore
environment reaches `CHECKPOINT BEGIN: … enable_usb` and waits there. Log times count from power-on, U-Boot included.

In every ramdisk run, board and QEMU, `kernelmanagerd` exits because it can't make its temporary directory; the boot
goes on. The restore ramdisk has no shell. Its `launchd` starts Apple's restore daemon, which logs `CHECKPOINT` lines; with no
drivers it can't reach any disk.

- XNU sees each core's real `MPIDR_EL1` (cores differ in `Aff1`), since its GICv3 driver matches redistributors and
  addresses SGIs by it. One patch widens the reset path's `Aff0`-only core lookup.
- XNU here expects identical cores. How it schedules across A55 and A76 has not been measured.
- Memory is `0x42f04000`–`0xdef04000` (2.4 GiB), below the first range Linux reports as reserved. The rest is unused.
- The wall clock does not advance: RK3588 has no PL031, so XNU's driver reads a page of zeros.
- XNU only has a PL011 driver that this platform matches, so `board_rk3588.py` rewrites its init, transmit-ready and
  receive-ready routines for the 8250. U-Boot's line settings stay. Transmit has run on the board; receive has not.

`--qemu-virt` packs the same layout for QEMU's `virt` machine, without the serial patches. That image boots XNU on an
emulated A55 with up to four cores numbered in `Aff0`. Two cores at affinities `0` and `0x100`, the board's shape, also
reach the restore environment; that used QEMU's 17th core and a test script not in the repository. Without a ramdisk it reaches the wait for a root device with one or two GIC security states (with two,
after the test-only flash patches in `boot_vma2_qemu.py`). With the ramdisk and one state, the restore environment runs
as far as enabling USB. QEMU's own device tree sits at `0x40000000`, so it can't load the flat file
whole; load the parts at their addresses.

## USB

Experimental. Malum's own xHCI driver (`malum-kext/xhci_rp1.cpp`, as on the Pi 5) drives
one DWC3 controller: the USB 2.0 port beside the Ethernet jack, which shares it with the Type-C port. Low-speed devices
in the blue port go to EHCI/OHCI, which nothing here drives. `xhci_board_rk3588.cpp` has the board's part. USB disks are
published after the root volume is found.

On a board, booted from NVMe, a low-speed keyboard (Lite-On `04ca:004b`) enumerated, both its HID interfaces were
opened by macOS's HID event driver, and its key reports arrived without transfer errors. Unplugging and replugging,
hubs, mice and USB disks have not been tried.

Apple's USB stack (`--apple-usb`) can't drive this controller: it has one interrupter, and Apple's driver gave up
on a board, asking for three.

## Board facts read under Linux

From an Orange Pi 5 with 16 GB, DietPi with kernel 6.18.60:

| | |
|---|---|
| Cores | 4 × Cortex-A55 r2p0 (MPIDR Aff1 0–3, boot), 4 × Cortex-A76 r4p0 (Aff1 4–7) |
| System counter | 24 MHz |
| PSCI | 1.1, SMC |
| GIC-600 | GICD `0xfe600000`, GICR `0xfe680000` (128 KiB per core), MBI frame `0xfe610000` for SPIs 424–479 |
| GIC security, vendor BL31 | `GICD_CTLR.DS=0`, `SCR_EL3.FIQ=1` |
| RAM | `0x00200000`–`0xefffffff` and `0x100000000`–`0x3fbffffff` (top reserved from `0x3ec000000`), then two smaller ranges |
| Debug UART | DW 8250 at `0xfeb50000`, 32-bit registers |
| Ethernet PHY | Motorcomm YT8531 (ID `0x4f51e91b`) |
| SPI NOR | 16 MiB, blank |
