/* SPDX-License-Identifier: MIT */
/* RK3588 CPU clocks. U-Boot (mainline 5508406, orangepi-5) leaves the four A55 dividing their 900 MHz PLL by two
 * and the four A76 on the 24 MHz crystal divided by two, and XNU has no driver that would change either.
 *
 * Registers and field meanings are Linux 6.12's drivers/clk/rockchip (clk-rk3588.c, clk-pll.c). The speeds need
 * no voltage change: a board's A76 regulators were set to 0.8 V, and Linux's table (rk3588-opp.dtsi) runs the A76
 * at 1200 MHz and the A55 at 1008 MHz from 0.675 V. The A55 rail cannot be read from U-Boot.
 *
 * Every register takes a write mask in its upper half. The includer supplies rk_read32() and rk_write32().
 * Call with the A76 cores still off, from an A55. */
#pragma once
#include <stdint.h>

#define RK_DSU_CRU 0xfd818000u /* shared L3 and the A55 */
#define RK_B0_CRU 0xfd810000u  /* first A76 pair */
#define RK_B1_CRU 0xfd812000u  /* second A76 pair */
#define RK_DSU_CLKSEL(n) (RK_DSU_CRU + 0x300u + 4u * (n))
#define RK_BIG_CLKSEL(cru, n) ((cru) + 0x300u + 4u * (n))
#define RK_PLL_MODE(cru) ((cru) + 0x280u)
#define RK_B0_PLL RK_B0_CRU /* PLL_CON(0) */
#define RK_B1_PLL (RK_B1_CRU + 0x20u)

#define RK_HIWORD(mask, shift, value) (((uint32_t)(mask) << ((shift) + 16)) | ((uint32_t)(value) << (shift)))

#define RK_LOCK_POLLS 100000u /* each poll is a device read, so well over the PLL's lock time */

/* Set a stopped-over PLL to 24 MHz * 200 / 2 >> 1 = 1200 MHz and wait for lock. */
static inline int rk_pll_1200mhz(uint32_t cru, uint32_t pll) {
    rk_write32(RK_PLL_MODE(cru), RK_HIWORD(0x3, 0, 0));                  /* output the crystal */
    rk_write32(pll + 0x4, RK_HIWORD(0x1, 13, 1));                        /* power down */
    rk_write32(pll + 0x0, RK_HIWORD(0x3ff, 0, 200));                     /* m */
    rk_write32(pll + 0x4, RK_HIWORD(0x3f, 0, 2) | RK_HIWORD(0x7, 6, 1)); /* p, s */
    rk_write32(pll + 0x8, RK_HIWORD(0xffff, 0, 0));                      /* k */
    rk_write32(pll + 0x4, RK_HIWORD(0x1, 13, 0));                        /* power up */
    for (uint32_t i = 0; i < RK_LOCK_POLLS; ++i)
        if (rk_read32(pll + 0x18) & (1u << 15)) return 1;
    return 0;
}

/* One A76 pair. Without lock it stays on the crystal, undivided. */
static inline int rk_raise_big_pair(uint32_t cru, uint32_t pll) {
    rk_write32(RK_BIG_CLKSEL(cru, 0), RK_HIWORD(0x3, 6, 0)); /* cores on the crystal while the PLL moves */
    const int locked = rk_pll_1200mhz(cru, pll);
    if (locked) rk_write32(RK_PLL_MODE(cru), RK_HIWORD(0x3, 0, 1));
    rk_write32(RK_BIG_CLKSEL(cru, 0), RK_HIWORD(0x1f, 8, 0)); /* first core's divider */
    rk_write32(RK_BIG_CLKSEL(cru, 1), RK_HIWORD(0x1f, 0, 0)); /* second core's */
    if (locked) rk_write32(RK_BIG_CLKSEL(cru, 0), RK_HIWORD(0x3, 6, 2));
    return locked;
}

/* Returns a bit per A76 pair whose PLL locked: 3 when both did. */
static inline unsigned rk_raise_cpu_clocks(void) {
    /* The shared cache takes the A55 PLL, undivided, before the A76 PLLs it may be fed from change. */
    rk_write32(RK_DSU_CLKSEL(0), RK_HIWORD(0x3, 12, 2) | RK_HIWORD(0x1f, 0, 0));
    rk_write32(RK_DSU_CLKSEL(6), RK_HIWORD(0x1f, 0, 0) | RK_HIWORD(0x1f, 7, 0)); /* A55 cores 0, 1 */
    rk_write32(RK_DSU_CLKSEL(7), RK_HIWORD(0x1f, 0, 0) | RK_HIWORD(0x1f, 7, 0)); /* A55 cores 2, 3 */
    unsigned locked = rk_raise_big_pair(RK_B0_CRU, RK_B0_PLL) ? 1u : 0u;
    if (rk_raise_big_pair(RK_B1_CRU, RK_B1_PLL)) locked |= 2u;
    return locked;
}
