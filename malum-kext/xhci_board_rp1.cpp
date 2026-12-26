/* Pi 5: the two xHCI controllers inside RP1, and what rp1.dtsi asks of their DWC3 global registers. */

#include "boot_device.hpp"
#include "dwc3_quirks.hpp"
#include "eth_rp1_macb.hpp"
#include "malum_platform.hpp"
#include "vma2_kpi.hpp"
#include "xhci_board.hpp"

namespace malum::xhci::board {
namespace {

inline constexpr uint32_t kDwc3Gsbuscfg0 = 0xC100u;
inline constexpr uint32_t kDwc3Gsbuscfg1 = 0xC104u;
inline constexpr uint32_t kDwc3Gctl = 0xC110u;

/* malum_usb_quirks=0 restores the earlier values exactly (pipe field 8, no quirk bits). */
bool quirks_wanted() noexcept {
    uint32_t quirks_arg = 1u;
    kpi_PE_parse_boot_argn("malum_usb_quirks", &quirks_arg, sizeof(quirks_arg));
    return quirks_arg != 0u;
}

} // namespace

uint64_t controller_phys(uint32_t idx) noexcept {
    return malum::eth::rp1_bar1_phys() + 0x200000ULL + idx * 0x100000ULL;
}

void before_reset(MmioRegion &mmio, uint32_t snpsid) noexcept {
    /* Configure Synopsys DWC3 global registers (rp1.dtsi: host mode + axi-pipe-limit=8). */
    const bool quirks = quirks_wanted();
    if ((snpsid >> 16) == 0x5533u || (snpsid >> 16) == 0x3331u) {
        uint32_t gctl = mmio.rd32(kDwc3Gctl);
        gctl = (gctl & ~(3u << 12)) | (1u << 12); /* PRTCAPDIR = Host */
        mmio.wr32(kDwc3Gctl, gctl);
        mmio.wr32(kDwc3Gsbuscfg0, (mmio.rd32(kDwc3Gsbuscfg0) & ~0xFFu) | 0x0Eu);
        /* The field holds the limit minus one: the DT's limit of 8 is written as 7. */
        const uint32_t bus1 = mmio.rd32(kDwc3Gsbuscfg1);
        mmio.wr32(kDwc3Gsbuscfg1, quirks ? dwc3::gsbuscfg1_with_pipe_limit(bus1, dwc3::kAxiPipeLimit)
                                         : ((bus1 & ~0xF00u) | (dwc3::kLegacyPipeField << 8)));
    }
}

void after_reset(MmioRegion &mmio, uint32_t snpsid, uint32_t idx) noexcept {
    const bool quirks = quirks_wanted();
    /* Pi 5 DT quirk bits (dwc3_quirks.hpp), applied after HCRST and before Run/Stop so they hold
     * whether or not the reset touches the global block. DWC_usb3 only: the GTXTHRCFG layout
     * differs on DWC_usb31/32. The log shows the read-back so a missing bit is visible. */
    if (quirks && dwc3::is_dwc_usb3(snpsid)) {
        const uint32_t bus1_was = mmio.rd32(dwc3::kGsbuscfg1);
        mmio.wr32(dwc3::kGsbuscfg1, dwc3::gsbuscfg1_with_pipe_limit(bus1_was, dwc3::kAxiPipeLimit));
        mmio.wr32(dwc3::kGtxthrcfg, dwc3::gtxthrcfg_host(mmio.rd32(dwc3::kGtxthrcfg)));
        mmio.wr32(dwc3::kGusb3pipectl0, dwc3::pipectl_with_quirks(mmio.rd32(dwc3::kGusb3pipectl0)));
        if (dwc3::has_guctl1(snpsid))
            mmio.wr32(dwc3::kGuctl1, dwc3::guctl1_with_quirks(mmio.rd32(dwc3::kGuctl1)));
        klog("[MALUM-USB] xHCI%u DWC3 quirks: GSBUSCFG1 0x%08x->0x%08x GTXTHRCFG=0x%08x GUCTL1=0x%08x "
             "GUSB3PIPECTL0=0x%08x\n",
             idx, bus1_was, mmio.rd32(dwc3::kGsbuscfg1), mmio.rd32(dwc3::kGtxthrcfg),
             mmio.rd32(dwc3::kGuctl1), mmio.rd32(dwc3::kGusb3pipectl0));
    } else {
        klog("[MALUM-USB] xHCI%u DWC3 quirks skipped (%s, GSNPSID=0x%08x)\n", idx,
             quirks ? "not DWC_usb3" : "malum_usb_quirks=0", snpsid);
    }
}

bool is_recorded_root(const uint8_t *gpt_entry) noexcept {
    return bootdev::entry_is_recorded_root(gpt_entry);
}

bool publish_before_root(bool has_apfs, bool holds_recorded_root, const char *who) noexcept {
    return bootdev::publish_before_root(bootdev::Transport::Usb, has_apfs, holds_recorded_root, who);
}

} // namespace malum::xhci::board
