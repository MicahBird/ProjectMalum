#pragma once
/* The RK3588's Synopsys DWMAC 4.20a Ethernet MAC: registers, descriptors and the decisions eth_rk3588_gmac.cpp
 * takes from them. Freestanding, so tests/rk3588_gmac_driver.cpp can check it on the host.
 * Offsets and bits as in Linux's dwmac4.h, dwmac4_dma.h and dwmac4_descs.h; the RK3588 clock and reset bits as
 * in U-Boot's dwc_eth_qos_rockchip.c and rst-rk3588.c. */

#include <stdint.h>

namespace malum::gmac {

/* GMAC1, the Orange Pi 5's only port, and the two blocks of system registers beside it. */
inline constexpr uint64_t kMacBase = 0xfe1c0000ULL;
inline constexpr uint64_t kPhpGrfBase = 0xfd5b0000ULL;
inline constexpr uint64_t kCruBase = 0xfd7c0000ULL;

/* SRST_A_GMAC1: SOFTRST_CON32 bit 11. Writes take a mask in the upper half. */
inline constexpr uint32_t kCruReset = 0xa00u + 32u * 4u;
inline constexpr uint32_t kCruGmacResetRelease = 1u << (11 + 16);

/* MAC */
inline constexpr uint32_t kMacConfig = 0x000u, kPacketFilter = 0x008u, kRxqCtrl0 = 0x0a0u, kVersion = 0x110u,
                          kHwFeature1 = 0x120u, kMdioAddress = 0x200u, kMdioData = 0x204u,
                          kAddressHigh = 0x300u, kAddressLow = 0x304u;
inline constexpr uint32_t kConfigRe = 1u << 0, kConfigTe = 1u << 1, kConfigDm = 1u << 13,
                          kConfigFes = 1u << 14, kConfigPs = 1u << 15, kConfigAcs = 1u << 20,
                          kConfigCst = 1u << 21;
inline constexpr uint32_t kFilterPromiscuous = 1u << 0, kFilterAllMulticast = 1u << 4;
inline constexpr uint32_t kAddressEnable = 1u << 31;
inline constexpr uint32_t kRxq0ForDcb = 2u;
inline constexpr uint32_t kSynopsysVersion = 0x51u;

/* MTL, queue 0 */
inline constexpr uint32_t kTxqMode = 0xd00u, kTxqWeight = 0xd18u, kRxqMode = 0xd30u;

/* DMA, channel 0 */
inline constexpr uint32_t kDmaMode = 0x1000u, kSysBus = 0x1004u, kChControl = 0x1100u, kTxControl = 0x1104u,
                          kRxControl = 0x1108u, kTxListHigh = 0x1110u, kTxList = 0x1114u,
                          kRxListHigh = 0x1118u, kRxList = 0x111cu, kTxTail = 0x1120u, kRxTail = 0x1128u,
                          kTxRingLength = 0x112cu, kRxRingLength = 0x1130u, kIntEnable = 0x1134u,
                          kChStatus = 0x1160u;
inline constexpr uint32_t kDmaSoftReset = 1u << 0;
inline constexpr uint32_t kRxStarved = 1u << 7; /* RBU in ChStatus */
inline constexpr uint32_t kStart = 1u << 0;     /* ST in TxControl, SR in RxControl */
inline constexpr uint32_t kTxSecondFrame = 1u << 4;
inline constexpr uint32_t kPblTimes8 = 1u << 16;
/* Two outstanding reads, bursts of 4, 8 and 16 beats, as U-Boot sets it. */
inline constexpr uint32_t kSysBusValue = (2u << 16) | (1u << 3) | (1u << 2) | (1u << 1);

struct Descriptor {
    volatile uint32_t des0, des1, des2, des3;
};
static_assert(sizeof(Descriptor) == 16u);

inline constexpr uint32_t kOwn = 1u << 31, kFirst = 1u << 29, kLast = 1u << 28, kBuffer1Valid = 1u << 24,
                          kErrorSummary = 1u << 15, kLengthMask = 0x7fffu;

inline constexpr uint32_t kBufferBytes = 2048u;
inline constexpr uint32_t kMaxFrame = 1518u; /* with one VLAN tag, without FCS */

/* The frame length in a written-back receive descriptor, 0 if it holds no usable frame. */
constexpr uint32_t rx_length(uint32_t des3) noexcept {
    if ((des3 & (kOwn | kErrorSummary)) || (des3 & (kFirst | kLast)) != (kFirst | kLast)) return 0u;
    const uint32_t length = des3 & kLengthMask;
    return length >= 14u && length <= kBufferBytes - 2u ? length : 0u;
}

struct Link {
    bool up;
    uint32_t speed_mbps;
    bool full_duplex;
    constexpr bool operator==(const Link &) const noexcept = default;
};

/* IEEE 802.3 clause 22 registers 1, 4, 5, 9 and 10, after auto-negotiation: the best mode both ends offer.
 * A read that failed is negative, and a bus nobody drives reads 0xffff: both mean no link. */
constexpr Link resolve_link(int bmsr, int advertised, int partner, int gigabit,
                            int gigabit_partner) noexcept {
    constexpr Link down{false, 0u, false};
    const int all[] = {bmsr, advertised, partner, gigabit, gigabit_partner};
    for (const int value : all)
        if (value < 0 || value == 0xffff) return down;
    if ((bmsr & 0x24) != 0x24) return down; /* link status, auto-negotiation complete */
    if ((gigabit & 0x200) && (gigabit_partner & 0x800)) return {true, 1000u, true};
    if ((gigabit & 0x100) && (gigabit_partner & 0x400)) return {true, 1000u, false};
    const int common = advertised & partner;
    if (common & 0x100) return {true, 100u, true};
    if (common & 0x080) return {true, 100u, false};
    if (common & 0x040) return {true, 10u, true};
    if (common & 0x020) return {true, 10u, false};
    return down;
}

/* MAC_CONFIGURATION for a negotiated mode, without the enable bits. */
constexpr uint32_t mac_config(uint32_t speed_mbps, bool full_duplex) noexcept {
    uint32_t config = kConfigCst | kConfigAcs; /* strip the FCS */
    if (speed_mbps == 100u) config |= kConfigPs | kConfigFes;
    if (speed_mbps == 10u) config |= kConfigPs;
    if (full_duplex) config |= kConfigDm;
    return config;
}

/* PHP GRF CLK_CON1 for GMAC1: RGMII, clocked by the CRU, not gated, and the divider for the speed
 * (125, 25 or 2.5 MHz). Bits 5 to 9, mask in the upper half. */
inline constexpr uint32_t kGrfClockControl = 0x70u;
constexpr uint32_t clock_control(uint32_t speed_mbps) noexcept {
    const uint32_t divider = speed_mbps == 100u ? 3u : speed_mbps == 10u ? 2u : 0u;
    return (0x1fu << (5 + 16)) | (1u << 9) | (divider << 7);
}

/* MAC_MDIO_ADDRESS for one clause 22 access, MDC divider for a 100 to 150 MHz bus clock as U-Boot picks it. */
constexpr uint32_t mdio_command(uint32_t phy, uint32_t reg, bool write) noexcept {
    return ((phy & 31u) << 21) | ((reg & 31u) << 16) | (1u << 8) | ((write ? 1u : 3u) << 2) | 1u;
}

/* The queues get the whole FIFO, whose size HW_FEATURE1 gives as log2(bytes / 128). */
constexpr uint32_t fifo_bytes(uint32_t feature1, bool transmit) noexcept {
    return 128u << ((feature1 >> (transmit ? 6 : 0)) & 31u);
}
constexpr uint32_t txq_mode(uint32_t feature1) noexcept {
    const uint32_t size = fifo_bytes(feature1, true) / 256u - 1u;
    return (size << 16) | (1u << 3) /* enabled */ | (1u << 1) /* store and forward */;
}
constexpr uint32_t rxq_mode(uint32_t feature1) noexcept {
    const uint32_t size = fifo_bytes(feature1, false) / 256u - 1u;
    return (size << 20) | (1u << 5) /* store and forward */;
}

} // namespace malum::gmac
