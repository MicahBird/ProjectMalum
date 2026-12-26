#pragma once
/* The Raspberry Pi 5 side of nvme_bcm2712.cpp: PCIe1, the x1 connector. Included by that file only. */

#include "boot_device.hpp"
#include "led_bcm2712.hpp"
#include "malum_platform.hpp"
#include "pcie_bcm2712.hpp"
#include "pcie_link_wait.hpp"
#include "vma2_kpi.hpp"
#include <stdint.h>

namespace malum::nvme::port {

struct Endpoint {
    uint32_t id; /* device << 16 | vendor */
    uint64_t bar0_pa;
    uint8_t link_gen;
    uint8_t link_width;
};

inline constexpr uint32_t kStatusPhylinkup = (1u << 4);
inline constexpr uint32_t kStatusDlActive = (1u << 5);
inline constexpr uint32_t kCapLinkStatusOff = 0xBCu;

inline bool link_up(MmioRegion &rc) noexcept {
    constexpr uint32_t kUp = kStatusPhylinkup | kStatusDlActive;
    return (rc.rd32(platform::kPcieMiscPcieStatus) & kUp) == kUp;
}

inline uint32_t cfg_rd32(MmioRegion &rc, uint16_t off) noexcept {
    return pcie::ep_rd32(rc, off);
}

inline void cfg_wr32(MmioRegion &rc, uint16_t off, uint32_t value) noexcept {
    pcie::ep_wr32(rc, off, value);
}

inline uint64_t dma_address(uint64_t phys) noexcept {
    return platform::phys_to_bcm2712_dma(phys);
}

inline void activity() noexcept {
    led::activity();
}

/* The firmware's device tree has PCIe1's MSI wired the way the driver expects. */
inline bool msi_wired() noexcept {
    return bootdev::pcie1_msi();
}

inline bool is_recorded_root(const uint8_t *gpt_entry) noexcept {
    return bootdev::entry_is_recorded_root(gpt_entry);
}

inline bool publish_before_root(bool has_apfs, bool holds_recorded_root, const char *who) noexcept {
    return bootdev::publish_before_root(bootdev::Transport::Nvme, has_apfs, holds_recorded_root, who);
}

/* Brings the link up if needed, checks that the endpoint is an NVMe drive and sets `command` in its PCI
 * Command register. rc is left mapped for the calls above. */
inline bool attach(MmioRegion &rc, uint32_t command, Endpoint &out) noexcept {
    uint32_t nvme_arg = 1u;
    const bool has_nvme_arg = kpi_PE_parse_boot_argn("malum_nvme", &nvme_arg, sizeof(nvme_arg));
    if (!pcie::nvme_enabled(has_nvme_arg, nvme_arg)) {
        klog("[PI5-NVME] skipped (malum_nvme=0)\n");
        return false;
    }

    if (!rc.map(platform::kPcie1RcBase, 0x10000u)) return false;

    if (!link_up(rc)) {
        /* Speed limit: boot-arg pi5_pcie_gen=1..3 wins, then config.txt dtparam=pciex1_gen
         * (firmware FDT max-link-speed, as Linux brcm_pcie_set_gen() uses it), then Gen 2. */
        const uint32_t dt_gen = bootdev::pcie1_link_speed();
        uint32_t gen = 0u;
        const bool from_arg =
            kpi_PE_parse_boot_argn("pi5_pcie_gen", &gen, sizeof(gen)) && gen >= 1u && gen <= 3u;
        if (!from_arg) gen = dt_gen ? dt_gen : 2u;
        klog("[PI5-NVME] PCIe1 link down (status=0x%08x); bringing up RC at Gen%u (%s)\n",
             rc.rd32(platform::kPcieMiscPcieStatus), gen,
             from_arg ? "pi5_pcie_gen"
             : dt_gen ? "dtparam=pciex1_gen"
                      : "default");
        if (!pcie::bring_up_pcie1(rc, static_cast<uint8_t>(gen))) {
            klog("[PI5-NVME] PCIe1 bring-up failed (no NVMe SSD attached?)\n");
            return false;
        }
    }

    const uint32_t lnksta = rc.rd32(kCapLinkStatusOff) >> 16;
    out.link_gen = static_cast<uint8_t>(lnksta & 0xFu);
    out.link_width = static_cast<uint8_t>((lnksta >> 4) & 0x3Fu);

    /* Program proven BCM2712 64 GiB hole-free inbound DMA (RC_BAR4=0x15 + UBUS_BAR4_REMAP) */
    platform::configure_bcm2712_inbound_dma(rc);

    out.id = cfg_rd32(rc, 0x00u);
    const uint32_t cls = cfg_rd32(rc, 0x08u);
    if (out.id == 0xFFFFFFFFu || out.id == 0u || ((cls >> 8) & 0xFFFFFFu) != 0x010802u) {
        klog("[PI5-NVME] PCIe1 Gen%u x%u endpoint id=0x%08x class=0x%06x is not NVMe\n", out.link_gen,
             out.link_width, out.id, (cls >> 8) & 0xFFFFFFu);
        return false;
    }

    const uint32_t cmd_reg = cfg_rd32(rc, 0x04u);
    cfg_wr32(rc, 0x04u, (cmd_reg & 0xFFFFu) | command);

    const uint32_t bar0_lo = cfg_rd32(rc, 0x10u) & ~0xFu;
    const uint32_t bar0_hi = cfg_rd32(rc, 0x14u);
    out.bar0_pa = (static_cast<uint64_t>(bar0_hi) << 32) | bar0_lo;
    if (out.bar0_pa < platform::kPcie1MemBase)
        out.bar0_pa = platform::kPcie1MemBase | (out.bar0_pa & 0xFFFFFFFu);
    return true;
}

} // namespace malum::nvme::port
