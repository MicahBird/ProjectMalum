/* Orange Pi 5: the DWC3 xHCI behind the USB 2.0 port beside the Ethernet jack, which shares it with the Type-C
 * port. The blue port's low-speed devices go to EHCI/OHCI, which nothing here drives.
 *
 * U-Boot does not drive this controller and leaves it in device mode. The port gets 5 V on GPIO3 C0 (the
 * DeviceTree's vbus_typec), its unused USB 3 half is disabled as Linux's phy-rockchip-usbdp.c does, and the USB 2
 * interface is set as Linux's dwc3/core.c sets it for this DeviceTree node. */

#include "malum_platform.hpp"
#include "vma2_kpi.hpp"
#include "xhci_board.hpp"

namespace malum::xhci::board {
namespace {

constexpr uint64_t kXhciPhys = 0xfc000000ULL;

constexpr uint64_t kGpio3Phys = 0xfec40000ULL;
constexpr uint32_t kGpioDataHigh = 0x04u; /* pins 16..31; upper half of the word is the write mask */
constexpr uint32_t kGpioDirectionHigh = 0x0cu;
constexpr uint32_t kVbusPin = 0x00010001u; /* pin 16 = C0: write it, to 1 */
constexpr uint64_t kUsbGrfPhys = 0xfd5ac000ULL;
constexpr uint32_t kGrfUsb3Otg0 = 0x1cu;
constexpr uint32_t kGrfUsb3Disable = 0xffff0188u;

constexpr uint32_t kGctl = 0xc110u;
constexpr uint32_t kGctlPrtcapMask = 3u << 12;
constexpr uint32_t kGctlPrtcapHost = 1u << 12;
constexpr uint32_t kGuctl1 = 0xc11cu;
constexpr uint32_t kGuctl1TxIpgapLinecheckDisable = 1u << 28;
constexpr uint32_t kGusb2Phycfg = 0xc200u;
constexpr uint32_t kPhycfgPhyif16Bit = 1u << 3; /* phy_type "utmi_wide" */
constexpr uint32_t kPhycfgSuspendPhy = 1u << 6;
constexpr uint32_t kPhycfgEnableSleep = 1u << 8;
constexpr uint32_t kPhycfgTurnaroundMask = 0xfu << 10;
constexpr uint32_t kPhycfgTurnaround16Bit = 5u << 10;
constexpr uint32_t kPhycfgFreeClockExists = 1u << 30;

} // namespace

uint64_t controller_phys(uint32_t) noexcept {
    MmioRegion gpio, grf;
    if (!gpio.map(kGpio3Phys, 0x100u) || !grf.map(kUsbGrfPhys, 0x100u)) return 0u;
    gpio.wr32(kGpioDataHigh, kVbusPin);
    gpio.wr32(kGpioDirectionHigh, kVbusPin);
    grf.wr32(kGrfUsb3Otg0, kGrfUsb3Disable);
    return kXhciPhys;
}

void before_reset(MmioRegion &mmio, uint32_t snpsid) noexcept {
    if ((snpsid >> 16) != 0x5533u) return;
    mmio.wr32(kGctl, (mmio.rd32(kGctl) & ~kGctlPrtcapMask) | kGctlPrtcapHost);
    const uint32_t phy = mmio.rd32(kGusb2Phycfg) & ~(kPhycfgSuspendPhy | kPhycfgEnableSleep |
                                                     kPhycfgTurnaroundMask | kPhycfgFreeClockExists);
    mmio.wr32(kGusb2Phycfg, phy | kPhycfgPhyif16Bit | kPhycfgTurnaround16Bit);
    mmio.wr32(kGuctl1, mmio.rd32(kGuctl1) | kGuctl1TxIpgapLinecheckDisable);
    klog("[MALUM-USB] GUSB2PHYCFG=0x%08x GUCTL1=0x%08x\n", mmio.rd32(kGusb2Phycfg), mmio.rd32(kGuctl1));
}

void after_reset(MmioRegion &, uint32_t, uint32_t) noexcept {}

/* The startup disk is NVMe and nothing records a USB one, so USB disks wait until the root volume is found. */
bool is_recorded_root(const uint8_t *) noexcept {
    return false;
}

bool publish_before_root(bool, bool, const char *) noexcept {
    return false;
}

} // namespace malum::xhci::board
