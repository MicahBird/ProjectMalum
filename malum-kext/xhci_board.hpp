#pragma once
/* What differs between the boards' DWC3 xHCI controllers. The driver itself is xhci_rp1.cpp. */
#include "malum_platform.hpp"

#include <stdint.h>

namespace malum::xhci::board {

#ifdef MALUM_RK3588
inline constexpr uint32_t kNumControllers = 1u;
inline constexpr uint64_t kDmaHiMask = 0u; /* DMA sees RAM at its own addresses */
#else
inline constexpr uint32_t kNumControllers = 2u;
inline constexpr uint64_t kDmaHiMask = 0x1000000000ULL; /* RC_BAR4 64 GiB @ 0x10_0000_0000 */
#endif

/* Physical base of controller `idx`, after whatever the board needs to reach it; 0 if it cannot be. */
uint64_t controller_phys(uint32_t idx) noexcept;
/* The DWC3 global registers, before the xHCI reset and after it. */
void before_reset(MmioRegion &mmio, uint32_t snpsid) noexcept;
void after_reset(MmioRegion &mmio, uint32_t snpsid, uint32_t idx) noexcept;

/* Startup-disk policy for USB disks, as bootdev::entry_is_recorded_root() and publish_before_root(). */
bool is_recorded_root(const uint8_t *gpt_entry) noexcept;
bool publish_before_root(bool has_apfs, bool holds_recorded_root, const char *who) noexcept;

} // namespace malum::xhci::board
