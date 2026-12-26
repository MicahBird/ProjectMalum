/* SPDX-License-Identifier: MIT */
/* rk3588_clocks.h against a register file that starts as a board's did under U-Boot. */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#define CHECK(x)                                                                                             \
    do {                                                                                                     \
        if (!(x)) {                                                                                          \
            fprintf(stderr, "line %d: %s\n", __LINE__, #x);                                                  \
            exit(1);                                                                                         \
        }                                                                                                    \
    } while (0)

static uint32_t rk_read32(uint32_t pa);
static void rk_write32(uint32_t pa, uint32_t value);
#include "../malum-xlate/rk3588_clocks.h"

static struct {
    uint32_t pa, value;
} regs[32];
static unsigned nregs;
static int b1_locks = 1;

static uint32_t *reg(uint32_t pa) {
    for (unsigned i = 0; i < nregs; ++i)
        if (regs[i].pa == pa) return &regs[i].value;
    CHECK(nregs < 32);
    regs[nregs].pa = pa;
    return &regs[nregs++].value;
}

static uint32_t rk_read32(uint32_t pa) {
    const int b0 = pa == RK_B0_PLL + 0x18, b1 = pa == RK_B1_PLL + 0x18;
    if (b0 || (b1 && b1_locks)) return (*reg(pa - 0x14) & (1u << 13)) ? 0 : 1u << 15; /* locks once powered */
    return *reg(pa);
}

static void rk_write32(uint32_t pa, uint32_t value) {
    const uint32_t mask = value >> 16;
    CHECK(mask != 0); /* a write without a mask changes nothing on the chip */
    /* The A76 PLLs move only after the shared cache has left them. */
    if ((pa >= RK_B0_PLL && pa <= RK_B0_PLL + 8) || (pa >= RK_B1_PLL && pa <= RK_B1_PLL + 8))
        CHECK(((*reg(RK_DSU_CLKSEL(0)) >> 12) & 3) == 2);
    /* Its rate fields change only while it is powered down and unused. */
    if (pa == RK_B0_PLL || pa == RK_B1_PLL) {
        const uint32_t cru = pa == RK_B0_PLL ? RK_B0_CRU : RK_B1_CRU;
        CHECK(*reg(pa + 4) & (1u << 13));
        CHECK((*reg(RK_PLL_MODE(cru)) & 3) == 0);
        CHECK(((*reg(RK_BIG_CLKSEL(cru, 0)) >> 6) & 3) == 0);
    }
    *reg(pa) = (*reg(pa) & ~mask) | (value & mask);
}

static void reset(void) {
    nregs = 0;
    *reg(RK_DSU_CLKSEL(6)) = 0x81;
    *reg(RK_DSU_CLKSEL(7)) = 0x81;
    for (uint32_t cru = RK_B0_CRU; cru <= RK_B1_CRU; cru += RK_B1_CRU - RK_B0_CRU) {
        *reg(RK_BIG_CLKSEL(cru, 0)) = 0x100;
        *reg(RK_BIG_CLKSEL(cru, 1)) = 0x5f81;
    }
    *reg(RK_B0_PLL + 4) = 0x3;
    *reg(RK_B1_PLL + 4) = 0x3;
}

static void check_pair(uint32_t cru, uint32_t pll, int locked) {
    const uint32_t m = *reg(pll), ps = *reg(pll + 4);
    CHECK(24u * (m & 0x3ff) / (ps & 0x3f) >> ((ps >> 6) & 7) == 1200u);
    CHECK(((*reg(RK_BIG_CLKSEL(cru, 0)) >> 8) & 0x1f) == 0);
    CHECK((*reg(RK_BIG_CLKSEL(cru, 1)) & 0x1f) == 0);
    CHECK((*reg(RK_BIG_CLKSEL(cru, 1)) & ~0x1fu) == 0x5f80); /* other fields kept */
    CHECK(((*reg(RK_BIG_CLKSEL(cru, 0)) >> 6) & 3) == (locked ? 2u : 0u));
    CHECK((*reg(RK_PLL_MODE(cru)) & 3) == (locked ? 1u : 0u));
}

int main(void) {
    reset();
    CHECK(rk_raise_cpu_clocks() == 3u);
    CHECK(*reg(RK_DSU_CLKSEL(6)) == 0 && *reg(RK_DSU_CLKSEL(7)) == 0);
    check_pair(RK_B0_CRU, RK_B0_PLL, 1);
    check_pair(RK_B1_CRU, RK_B1_PLL, 1);

    b1_locks = 0;
    reset();
    CHECK(rk_raise_cpu_clocks() == 1u);
    check_pair(RK_B0_CRU, RK_B0_PLL, 1);
    check_pair(RK_B1_CRU, RK_B1_PLL, 0);
    puts("ok");
    return 0;
}
