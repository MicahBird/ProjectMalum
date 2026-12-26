/* Host checks of malum-kext/eth_dwmac.hpp. */
#include "../malum-kext/eth_dwmac.hpp"

#include <cstdio>
#include <cstdlib>

using namespace malum::gmac;

#define CHECK(x)                                                                                                 \
    do {                                                                                                         \
        if (!(x)) {                                                                                              \
            std::fprintf(stderr, "line %d: %s\n", __LINE__, #x);                                                 \
            std::exit(1);                                                                                        \
        }                                                                                                        \
    } while (0)

int main() {
    /* Only a complete, error-free frame that the CPU owns and that fits its buffer. */
    CHECK(rx_length(kFirst | kLast | 64u) == 64u);
    CHECK(rx_length(kOwn | kFirst | kLast | 64u) == 0u);
    CHECK(rx_length(kFirst | kLast | kErrorSummary | 64u) == 0u);
    CHECK(rx_length(kFirst | 64u) == 0u);
    CHECK(rx_length(kLast | 64u) == 0u);
    CHECK(rx_length(kFirst | kLast | 13u) == 0u);
    CHECK(rx_length(kFirst | kLast | 2047u) == 0u);

    /* BMSR 0x0024: link up, negotiation done. */
    constexpr int up = 0x796d, all = 0x01e1;
    CHECK((resolve_link(up, all, 0xc5e1, 0x300, 0x3800) == Link{true, 1000u, true}));
    CHECK((resolve_link(up, all, 0xc5e1, 0x100, 0x0400) == Link{true, 1000u, false}));
    CHECK((resolve_link(up, all, 0x41e1, 0x300, 0) == Link{true, 100u, true}));
    CHECK((resolve_link(up, all, 0x00a1, 0, 0) == Link{true, 100u, false}));
    CHECK((resolve_link(up, all, 0x0061, 0, 0) == Link{true, 10u, true}));
    CHECK((resolve_link(up, all, 0x0021, 0, 0) == Link{true, 10u, false}));
    CHECK(!resolve_link(up, all, 0x0001, 0, 0).up);
    CHECK(!resolve_link(up & ~0x20, all, all, 0, 0).up);
    CHECK(!resolve_link(up & ~0x04, all, all, 0, 0).up);
    CHECK(!resolve_link(-1, all, all, 0, 0).up);
    CHECK(!resolve_link(0xffff, 0xffff, 0xffff, 0xffff, 0xffff).up);
    CHECK(!resolve_link(up, all, -1, 0x300, 0x3800).up);

    CHECK((mac_config(1000u, true) & (kConfigPs | kConfigFes | kConfigDm)) == kConfigDm);
    CHECK((mac_config(100u, true) & (kConfigPs | kConfigFes)) == (kConfigPs | kConfigFes));
    CHECK((mac_config(10u, false) & (kConfigPs | kConfigFes | kConfigDm)) == kConfigPs);
    CHECK(!(mac_config(1000u, true) & (kConfigRe | kConfigTe)));

    /* U-Boot's RK3588_GMAC_CLK_RGMII_DIV1/5/50 for GMAC1: bits 7 and 8, with CRU select (9) and no gate (6). */
    CHECK(clock_control(1000u) == 0x03e00200u);
    CHECK(clock_control(100u) == 0x03e00380u);
    CHECK(clock_control(10u) == 0x03e00300u);

    CHECK(mdio_command(1u, 2u, false) == 0x0022010du);
    CHECK(mdio_command(1u, 0u, true) == 0x00200105u);

    /* HW_FEATURE1 with 4 KiB transmit (field 5) and 8 KiB receive (field 6) FIFOs. */
    constexpr uint32_t feature1 = (5u << 6) | 6u;
    CHECK(fifo_bytes(feature1, true) == 4096u && fifo_bytes(feature1, false) == 8192u);
    CHECK(txq_mode(feature1) == ((15u << 16) | 0xau));
    CHECK(rxq_mode(feature1) == ((31u << 20) | 0x20u));
    return 0;
}
