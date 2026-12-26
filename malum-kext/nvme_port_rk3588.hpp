#pragma once
/* The Orange Pi 5 side of nvme_bcm2712.cpp: the RK3588S PCIe controller behind the M.2 slot (pcie@fe190000 in
 * the board's Linux device tree), a DesignWare root complex. Included by that file only.
 *
 * U-Boot brings the link up, numbers the bus and assigns the drive's BAR when `pci enum` runs; this file keeps
 * that setup and only points one outbound address window at the drive's config space. The link is left down if
 * `pci enum` did not run. Register layout from U-Boot's pcie_dw_common.[ch] and pcie_dw_rockchip.c. */

#include "vma2_kpi.hpp"
#include <stdint.h>

namespace malum::nvme::port {

struct Endpoint {
    uint32_t id; /* device << 16 | vendor */
    uint64_t bar0_pa;
    uint8_t link_gen;
    uint8_t link_width;
};

inline constexpr uint64_t kApbBase = 0xfe190000ULL;  /* Rockchip's own registers */
inline constexpr uint64_t kDbiBase = 0xa41000000ULL; /* the root port's config space */
inline constexpr uint64_t kAtuBase = kDbiBase + 0x300000u;
inline constexpr uint64_t kCfgBase = 0xf4000000ULL; /* window for the drive's config space */
inline constexpr uint32_t kCfgWindowBytes = 0x100000u;

inline constexpr uint32_t kApbLtssmStatus = 0x300u;
inline constexpr uint32_t kLtssmLinkUpMask = (3u << 16) | 0x3Fu; /* RDLH, SMLH, LTSSM state */
inline constexpr uint32_t kLtssmLinkUp = (3u << 16) | 0x11u;     /* both up, L0 */

/* Outbound window n is at kAtuBase + n * 0x200. */
inline constexpr uint32_t kAtuRegionStride = 0x200u;
inline constexpr uint32_t kAtuCtrl1 = 0x00u, kAtuCtrl2 = 0x04u, kAtuLowerBase = 0x08u, kAtuUpperBase = 0x0Cu;
inline constexpr uint32_t kAtuLimit = 0x10u, kAtuLowerTarget = 0x14u, kAtuUpperTarget = 0x18u;
inline constexpr uint32_t kAtuTypeMem = 0u, kAtuTypeCfg0 = 4u;
inline constexpr uint32_t kAtuEnable = 1u << 31;

inline constexpr uint32_t kRootId = 0x35881d87u;
inline constexpr uint32_t kDbiBusNumbers = 0x18u;
inline constexpr uint32_t kDbiLinkControlStatus = 0x80u;

inline MmioRegion g_drive_cfg{};

inline bool link_up(MmioRegion &apb) noexcept {
    return (apb.rd32(kApbLtssmStatus) & kLtssmLinkUpMask) == kLtssmLinkUp;
}

inline uint32_t cfg_rd32(MmioRegion &, uint16_t off) noexcept {
    return g_drive_cfg.rd32(off);
}

inline void cfg_wr32(MmioRegion &, uint16_t off, uint32_t value) noexcept {
    g_drive_cfg.wr32(off, value);
}

/* Inbound requests are not translated, so the drive uses physical addresses. The PCIe side does not snoop the
 * CPU's cache; the driver's cache maintenance covers that, as on the Pi. */
inline uint64_t dma_address(uint64_t phys) noexcept {
    return phys;
}

inline void activity() noexcept {} /* the board's LEDs have no driver */

/* Completions are polled: the drive's MSIs would go through the GIC's ITS, which nothing here sets up. */
inline bool msi_wired() noexcept {
    return false;
}

inline bool is_recorded_root(const uint8_t *) noexcept {
    return false; /* nothing records a root partition on this board yet */
}

/* The only disk driver on this board, so nothing has to register ahead of it. */
inline bool publish_before_root(bool, bool, const char *) noexcept {
    return true;
}

/* The memory window U-Boot set up, outbound window 0, must be an identity mapping that holds the BAR. */
inline bool in_memory_window(const MmioRegion &atu, uint64_t pa, uint32_t bytes) noexcept {
    const uint64_t base = atu.rd32(kAtuLowerBase) | (uint64_t(atu.rd32(kAtuUpperBase)) << 32);
    const uint64_t target = atu.rd32(kAtuLowerTarget) | (uint64_t(atu.rd32(kAtuUpperTarget)) << 32);
    const uint64_t last = (base & ~0xFFFFFFFFULL) | atu.rd32(kAtuLimit);
    return (atu.rd32(kAtuCtrl2) & kAtuEnable) && atu.rd32(kAtuCtrl1) == kAtuTypeMem && base == target &&
           pa >= base && pa <= last && last - pa >= bytes - 1u;
}

inline bool attach(MmioRegion &apb, uint32_t command, Endpoint &out) noexcept {
    if (!apb.map(kApbBase, 0x1000u)) return false;
    if (!link_up(apb)) {
        klog("[RK-NVME] PCIe link down (LTSSM status 0x%08x); run `pci enum` in U-Boot before booting\n",
             apb.rd32(kApbLtssmStatus));
        return false;
    }

    MmioRegion dbi{}, atu{};
    if (!dbi.map(kDbiBase, 0x1000u) || !atu.map(kAtuBase, 2u * kAtuRegionStride)) return false;
    const uint32_t root = dbi.rd32(0x00u);
    const uint32_t bus = (dbi.rd32(kDbiBusNumbers) >> 8) & 0xFFu; /* secondary: the drive's */
    if (root != kRootId || bus == 0u) {
        klog("[RK-NVME] unexpected root port: id=0x%08x secondary bus %u\n", root, bus);
        return false;
    }

    /* Window 1 (U-Boot's I/O window, unused here) becomes config space of bus:0.0. */
    MmioRegion window{};
    if (!window.map(kAtuBase + kAtuRegionStride, kAtuRegionStride)) return false;
    window.wr32(kAtuCtrl2, 0u);
    window.wr32(kAtuLowerBase, static_cast<uint32_t>(kCfgBase));
    window.wr32(kAtuUpperBase, static_cast<uint32_t>(kCfgBase >> 32));
    window.wr32(kAtuLimit, static_cast<uint32_t>(kCfgBase + kCfgWindowBytes - 1u));
    window.wr32(kAtuLowerTarget, bus << 24);
    window.wr32(kAtuUpperTarget, 0u);
    window.wr32(kAtuCtrl1, kAtuTypeCfg0);
    window.wr32(kAtuCtrl2, kAtuEnable);
    if (!(window.rd32(kAtuCtrl2) & kAtuEnable)) {
        klog("[RK-NVME] the config window did not enable\n");
        return false;
    }
    if (!g_drive_cfg.map(kCfgBase, 0x1000u)) return false;

    const uint32_t link = dbi.rd32(kDbiLinkControlStatus) >> 16;
    out.link_gen = static_cast<uint8_t>(link & 0xFu);
    out.link_width = static_cast<uint8_t>((link >> 4) & 0x3Fu);

    out.id = cfg_rd32(apb, 0x00u);
    const uint32_t cls = cfg_rd32(apb, 0x08u);
    if (out.id == 0xFFFFFFFFu || out.id == 0u || ((cls >> 8) & 0xFFFFFFu) != 0x010802u) {
        klog("[RK-NVME] endpoint id=0x%08x class=0x%06x is not NVMe\n", out.id, (cls >> 8) & 0xFFFFFFu);
        return false;
    }

    const uint32_t bar0 = cfg_rd32(apb, 0x10u);
    out.bar0_pa = (bar0 & ~0xFu) | (uint64_t(cfg_rd32(apb, 0x14u)) << 32);
    if (!in_memory_window(atu, out.bar0_pa, 0x4000u)) {
        klog("[RK-NVME] BAR0 0x%llx is outside the memory window\n", out.bar0_pa);
        return false;
    }

    dbi.wr32(0x04u, (dbi.rd32(0x04u) & 0xFFFFu) | 0x0006u); /* the root port forwards both ways */
    cfg_wr32(apb, 0x04u, (cfg_rd32(apb, 0x04u) & 0xFFFFu) | command);
    return true;
}

} // namespace malum::nvme::port
