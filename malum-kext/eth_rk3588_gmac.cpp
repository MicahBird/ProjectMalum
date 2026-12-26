/* en0 on the Orange Pi 5: the RK3588's DWMAC with its Motorcomm YT8531 PHY.
 *
 * U-Boot's last transfer leaves pins, clock sources, RGMII delays and the negotiated PHY in place and the MAC in
 * reset, so a kernel that was not loaded through U-Boot's network stack is not supported. The driver is polled,
 * copies every frame between mbufs and uncached buffers, and offers macOS no offloads.
 *
 * It implements the part of eth_rp1_macb.hpp that eth_registry.cpp needs: board_mac and get_ifnet. */

#include "bsd_net.hpp"
#include "eth_dwmac.hpp"
#include "eth_rp1_macb.hpp"
#include "firmware_fdt.hpp"
#include "link_state.hpp"
#include "malum_platform.hpp"
#include "vma2_kpi.hpp"

namespace malum::eth {

namespace {

using namespace malum::gmac;

/* malum_el2.S leaves the address of U-Boot's device tree here (MALUM_FDT_HANDOFF). Both this word and the tree
 * lie outside the RAM XNU is given, which ends at kRamEnd (board_rk3588.py). */
constexpr uint64_t kFdtHandoff = 0x4007f000ULL;
constexpr uint64_t kRamEnd = 0xdef04000ULL;

constexpr uint32_t kRxCount = 1024u; /* 12 ms of full-sized frames at 1 Gbps */
constexpr uint32_t kTxCount = 128u;
constexpr uint32_t kBatch = 64u;

struct Driver {
    MmioRegion mac, grf, cru;
    platform::UncachedDmaRegion rings, rx_buffers, tx_buffers;
    Descriptor *rx, *tx;
    IOLock *tx_lock; /* the transmit ring, and the MAC while the link changes */
    ifnet_t ifp;
    uint32_t phy, rx_next, tx_head, tx_tail;
    Link link;
    uint8_t mac_address[6];
    bool running, online, promiscuous;
    uint64_t rx_frames, rx_dropped, rx_starved, tx_frames, tx_dropped;
};
Driver *g;

uint64_t tx_physical(uint32_t i) noexcept {
    return g->rings.phys + (kRxCount + i) * sizeof(Descriptor);
}

/* The FDT is copied out with aligned reads: it is mapped as device memory, which the parser's unaligned
 * accesses would fault on. */
bool read_fdt_mac(uint8_t out[6]) noexcept {
    MmioRegion handoff;
    if (!handoff.map(kFdtHandoff, 8u)) return false;
    const uint64_t pa = handoff.rd32(0u) | (uint64_t(handoff.rd32(4u)) << 32);
    MmioRegion header;
    if (pa < kRamEnd || pa >= (1ULL << 32) || !firmware::range_valid(pa, firmware::kFirmwareFdtHeader) ||
        !header.map(pa, firmware::kFirmwareFdtHeader)) {
        klog("[RK-GMAC] no device tree from U-Boot (handoff 0x%llx)\n", static_cast<unsigned long long>(pa));
        return false;
    }
    const uint32_t magic = __builtin_bswap32(header.rd32(0u)), total = __builtin_bswap32(header.rd32(4u));
    MmioRegion tree;
    const uint32_t bytes = (total + 3u) & ~3u;
    if (magic != 0xd00dfeedu || !firmware::range_valid(pa, total) || !tree.map(pa, bytes)) return false;
    auto *copy = static_cast<uint8_t *>(kpi_IOMallocData(bytes));
    if (!copy) return false;
    for (uint32_t i = 0; i < bytes; i += 4u) {
        const uint32_t word = tree.rd32(i);
        mem_copy(copy + i, &word, 4u);
    }
    const auto value = firmware::find_fdt_property(copy, total, "/ethernet@fe1c0000", "local-mac-address");
    bool ok = value.size == 6u && !(value.bytes[0] & 1u);
    if (ok) {
        mem_copy(out, value.bytes, 6u);
        ok = (out[0] | out[1] | out[2] | out[3] | out[4] | out[5]) != 0u;
    }
    kpi_IOFreeData(copy, bytes);
    return ok;
}

bool mdio_wait() noexcept {
    return platform::wait_us_until(10000u, 5u, [] { return !(g->mac.rd32(kMdioAddress) & 1u); });
}

int mdio_read(uint32_t reg) noexcept {
    if (!mdio_wait()) return -1;
    g->mac.wr32(kMdioAddress, mdio_command(g->phy, reg, false));
    if (!mdio_wait()) return -1;
    return static_cast<int>(g->mac.rd32(kMdioData) & 0xffffu);
}

/* The YT8531 sits at address 1 on this board; scan in case a revision moved it. */
bool find_phy() noexcept {
    for (uint32_t i = 0; i < 32u; ++i) {
        g->phy = (i + 1u) & 31u;
        const int id1 = mdio_read(2u), id2 = mdio_read(3u);
        if (id1 > 0 && id1 != 0xffff && id2 >= 0) {
            klog("[RK-GMAC] PHY %u, ID %04x:%04x\n", g->phy, id1, id2);
            return true;
        }
    }
    return false;
}

Link read_link() noexcept {
    (void)mdio_read(1u); /* the link bit latches low: the second read is the current state */
    const int bmsr = mdio_read(1u);
    return resolve_link(bmsr, mdio_read(4u), mdio_read(5u), mdio_read(9u), mdio_read(10u));
}

void write_mac_address() noexcept {
    const uint8_t *m = g->mac_address;
    g->mac.wr32(kAddressHigh, kAddressEnable | (uint32_t(m[5]) << 8) | m[4]);
    g->mac.wr32(kAddressLow, (uint32_t(m[3]) << 24) | (uint32_t(m[2]) << 16) | (uint32_t(m[1]) << 8) | m[0]);
}

void write_filter() noexcept {
    g->mac.wr32(kPacketFilter, kFilterAllMulticast | (g->promiscuous ? kFilterPromiscuous : 0u));
}

void apply_link(const Link &link) noexcept {
    g->link = link;
    if (!link.up) return;
    platform::ScopedIoLock guard(g->tx_lock);
    g->grf.wr32(kGrfClockControl, clock_control(link.speed_mbps));
    const uint32_t config = mac_config(link.speed_mbps, link.full_duplex);
    g->mac.wr32(kMacConfig, config);
    g->mac.wr32(kMacConfig, config | kConfigRe | kConfigTe);
}

void poll_link() noexcept {
    const Link link = read_link();
    if (link == g->link) return;
    const bool was_up = g->link.up;
    apply_link(link);
    klog("[RK-GMAC] link %s %u Mbps %s duplex\n", link.up ? "up" : "down", link.speed_mbps,
         link.full_duplex ? "full" : "half");
    if (g->ifp) {
        kpi_ifnet_set_baudrate(g->ifp, uint64_t(link.speed_mbps) * 1000000ULL);
        if (link.up != was_up) {
            LinkEvent event{sizeof(LinkEvent), 1u, 1u,  2u, 0u, link.up ? kEvLinkOn : kEvLinkOff,
                            kIfnetFamilyEther, 0u, "en"};
            (void)kpi_ifnet_event(g->ifp, &event);
        }
    }
    update_ethernet_stub_link(link.up, link.speed_mbps);
}

void arm_rx(uint32_t i) noexcept {
    Descriptor &d = g->rx[i];
    d.des0 = static_cast<uint32_t>(g->rx_buffers.phys + i * kBufferBytes);
    d.des1 = 0u;
    d.des2 = 0u;
    __asm__ volatile("dsb st" ::: "memory"); /* the address before the ownership */
    d.des3 = kOwn | kBuffer1Valid;
}

bool start_hardware() noexcept {
    g->cru.wr32(kCruReset, kCruGmacResetRelease);
    g->grf.wr32(kGrfClockControl, clock_control(1000u));
    kpi_IODelay(100u);
    const uint32_t version = g->mac.rd32(kVersion);
    klog("[RK-GMAC] MAC version 0x%08x, HW_FEATURE1 0x%08x\n", version, g->mac.rd32(kHwFeature1));
    if ((version & 0xffu) != kSynopsysVersion) return false;
    g->mac.wr32(kDmaMode, kDmaSoftReset);
    if (!platform::wait_us_until(100000u, 100u, [] { return !(g->mac.rd32(kDmaMode) & kDmaSoftReset); })) {
        klog("[RK-GMAC] DMA reset did not finish; it needs the PHY's clock, which U-Boot sets up\n");
        return false;
    }
    return true;
}

bool below_4g(const platform::UncachedDmaRegion &region) noexcept {
    return region.phys + region.size_bytes <= (1ULL << 32);
}

bool setup_rings() noexcept {
    if (!g->rings.alloc_combined((kRxCount + kTxCount) * sizeof(Descriptor)) ||
        !g->rx_buffers.alloc_combined(kRxCount * kBufferBytes) ||
        !g->tx_buffers.alloc_combined(kTxCount * kBufferBytes))
        return false;
    /* The MAC is given 32-bit addresses. */
    if (!below_4g(g->rings) || !below_4g(g->rx_buffers) || !below_4g(g->tx_buffers)) return false;
    g->rx = g->rings.as<Descriptor>();
    g->tx = g->rx + kRxCount;
    for (uint32_t i = 0; i < kRxCount; ++i)
        arm_rx(i);

    MmioRegion &mac = g->mac;
    const uint32_t feature1 = mac.rd32(kHwFeature1);
    const uint32_t tx_fifo_units = fifo_bytes(feature1, true) / 256u;
    mac.wr32(kTxqMode, txq_mode(feature1));
    mac.wr32(kTxqWeight, 0x10u);
    mac.wr32(kRxqMode, rxq_mode(feature1));
    mac.wr32(kRxqCtrl0, kRxq0ForDcb);
    write_mac_address();
    write_filter();

    mac.wr32(kSysBus, kSysBusValue);
    mac.wr32(kChControl, kPblTimes8);
    mac.wr32(kTxControl, ((tx_fifo_units < 32u ? tx_fifo_units : 32u) << 16) | kTxSecondFrame);
    mac.wr32(kRxControl, (8u << 16) | (kBufferBytes << 1));
    mac.wr32(kIntEnable, 0u);
    mac.wr32(kTxListHigh, 0u);
    mac.wr32(kTxList, static_cast<uint32_t>(tx_physical(0u)));
    mac.wr32(kTxRingLength, kTxCount - 1u);
    mac.wr32(kRxListHigh, 0u);
    mac.wr32(kRxList, static_cast<uint32_t>(g->rings.phys));
    mac.wr32(kRxRingLength, kRxCount - 1u);
    platform::dsb_sy();
    mac.wr32(kTxControl, mac.rd32(kTxControl) | kStart);
    mac.wr32(kRxControl, mac.rd32(kRxControl) | kStart);
    mac.wr32(kTxTail, static_cast<uint32_t>(tx_physical(0u)));
    mac.wr32(kRxTail, static_cast<uint32_t>(g->rings.phys + (kRxCount - 1u) * sizeof(Descriptor)));
    return true;
}

/* A frame copied into a new mbuf, its IP header on a 4-byte boundary. */
mbuf_t to_mbuf(const uint8_t *frame, uint32_t length) noexcept {
    mbuf_t m = nullptr;
    unsigned int one_chunk = 1u;
    if (kpi_mbuf_allocpacket(kMbufDontWait, length + 2u, &one_chunk, &m) != 0 || !m) return nullptr;
    auto *data = static_cast<uint8_t *>(kpi_mbuf_data(m));
    if (!data) {
        kpi_mbuf_freem(m);
        return nullptr;
    }
    mem_copy(data + 2u, frame, length);
    /* ether_demux wants the header apart and the mbuf starting at the payload. */
    kpi_mbuf_pkthdr_setheader(m, data + 2u);
    kpi_mbuf_setdata(m, data + 16u, length - 14u);
    kpi_mbuf_pkthdr_setlen(m, length - 14u);
    kpi_mbuf_pkthdr_setrcvif(m, g->ifp);
    kpi_mbuf_setnextpkt(m, nullptr);
    kpi_bpf_tap_in(g->ifp, kDltEn10mb, m, data + 2u, 14u);
    return m;
}

uint32_t receive() noexcept {
    mbuf_t head = nullptr, tail = nullptr;
    ifnet_stat_increment_param stats{};
    uint32_t done = 0u, last = 0u;
    for (; done < kBatch; ++done) {
        const uint32_t i = g->rx_next;
        const uint32_t des3 = g->rx[i].des3;
        if (des3 & kOwn) break;
        __asm__ volatile("dsb ld" ::: "memory"); /* the frame after the ownership */
        const uint32_t length = rx_length(des3);
        mbuf_t m = nullptr;
        if (length && g->running) m = to_mbuf(g->rx_buffers.as<uint8_t>() + i * kBufferBytes, length);
        if (m) {
            if (tail)
                kpi_mbuf_setnextpkt(tail, m);
            else
                head = m;
            tail = m;
            ++stats.packets_in;
            stats.bytes_in += length;
            if (!g->rx_frames++) klog("[RK-GMAC] first frame received, %u bytes\n", length);
        } else {
            ++g->rx_dropped;
            if (length)
                ++stats.dropped;
            else
                ++stats.errors_in;
        }
        arm_rx(i);
        last = i;
        g->rx_next = (i + 1u) % kRxCount;
    }
    if (done) {
        platform::dsb_sy();
        g->mac.wr32(kRxTail, static_cast<uint32_t>(g->rings.phys + last * sizeof(Descriptor)));
    }
    if (head) kpi_ifnet_input_extended(g->ifp, head, tail, &stats);
    return done;
}

/* Caller holds tx_lock. */
void reclaim_tx() noexcept {
    while (g->tx_tail != g->tx_head && !(g->tx[g->tx_tail].des3 & kOwn))
        g->tx_tail = (g->tx_tail + 1u) % kTxCount;
}

errno_t output(ifnet_t ifp, mbuf_t m) noexcept {
    if (!m) return 0;
    const size_t length = kpi_mbuf_pkthdr_len(m);
    bool sent = false;
    {
        platform::ScopedIoLock guard(g->tx_lock);
        reclaim_tx();
        const uint32_t i = g->tx_head, next = (i + 1u) % kTxCount;
        if (g->running && g->link.up && next != g->tx_tail && length >= 14u && length <= kMaxFrame &&
            kpi_mbuf_copydata(m, 0u, length, g->tx_buffers.as<uint8_t>() + i * kBufferBytes) == 0) {
            Descriptor &d = g->tx[i];
            d.des0 = static_cast<uint32_t>(g->tx_buffers.phys + i * kBufferBytes);
            d.des1 = 0u;
            d.des2 = static_cast<uint32_t>(length);
            __asm__ volatile("dsb st" ::: "memory");
            d.des3 = kOwn | kFirst | kLast | static_cast<uint32_t>(length);
            platform::dsb_sy();
            g->tx_head = next;
            g->mac.wr32(kTxTail, static_cast<uint32_t>(tx_physical(next)));
            sent = true;
        }
        sent ? ++g->tx_frames : ++g->tx_dropped;
    }
    if (sent) kpi_bpf_tap_out(ifp, kDltEn10mb, m, nullptr, 0u);
    kpi_mbuf_freem(m);
    kpi_ifnet_stat_increment_out(ifp, sent ? 1u : 0u, sent ? length : 0u, sent ? 0u : 1u);
    return 0;
}

errno_t ioctl(ifnet_t ifp, unsigned long command, void *data) noexcept {
    switch (command) {
    case kSiocSifFlags: {
        const uint16_t flags = kpi_ifnet_flags(ifp);
        g->promiscuous = (flags & kIffPromisc) != 0u;
        write_filter();
        g->running = (flags & kIffUp) != 0u;
        kpi_ifnet_set_flags(ifp, g->running ? kIffRunning : 0u, kIffRunning);
        return 0;
    }
    case kSiocAddMulti:
    case kSiocDelMulti:
    case kSiocSifMedia:
        return 0; /* all multicast is received; the medium is negotiated */
    case kSiocSifMtu:
        return data && static_cast<const IfReqMtu *>(data)->ifr_mtu == 1500 ? 0 : 22; /* EINVAL */
    case kSiocSifLladdr: {
        if (!data) return 22;
        mem_copy(g->mac_address, static_cast<const IfReqLladdr *>(data)->sa_data, 6u);
        write_mac_address();
        kpi_ifnet_set_lladdr(ifp, g->mac_address, 6u);
        return 0;
    }
    case kSiocGifMedia64:
    case kSiocGifMedia32:
    case kSiocGifXMedia64: {
        if (!data) return 22;
        auto *request = static_cast<IfMediaReq64 *>(data);
        const Link link = g->link;
        int active = kIfmEther;
        if (link.up) {
            active |= link.speed_mbps == 1000u ? kIfm1000T : link.speed_mbps == 100u ? kIfm100Tx : kIfm10T;
            active |= link.full_duplex ? kIfmFdx : kIfmHdx;
        }
        request->ifm_current = kIfmEther | kIfmAuto;
        request->ifm_mask = 0;
        request->ifm_status = kIfmAvalid | (link.up ? kIfmActive : 0);
        request->ifm_active = active;
        request->ifm_count = 0;
        return 0;
    }
    default:
        return kpi_ether_ioctl(ifp, static_cast<uint32_t>(command), data);
    }
}

/* The MAC ran out of receive buffers since the last look, and dropped whatever arrived meanwhile. */
void note_starvation() noexcept {
    if (!(g->mac.rd32(kChStatus) & kRxStarved)) return;
    g->mac.wr32(kChStatus, kRxStarved); /* write one to clear */
    ++g->rx_starved;
}

void worker(void *) {
    /* A 1 ms sleep must not stretch: the ring fills meanwhile. The Pi's driver does the same. */
    if (make_current_thread_realtime(2000u, 500u) != 0) klog("[RK-GMAC] no real-time policy\n");
    uint64_t next_link_us = 0u, next_report_us = 0u, reported = 0u;
    for (;;) {
        note_starvation();
        const uint32_t received = receive();
        const uint64_t now = now_usec();
        if (now >= next_link_us) {
            poll_link();
            next_link_us = now + link::poll_interval_us(g->link.up);
        }
        /* For a board nobody can log in to yet: what moved, at most every 30 s. */
        if (now >= next_report_us && g->rx_frames + g->tx_frames != reported) {
            reported = g->rx_frames + g->tx_frames;
            next_report_us = now + 30000000u;
            klog(
                "[RK-GMAC] rx %llu (%llu dropped, %llu times out of buffers), tx %llu (%llu dropped)\n",
                static_cast<unsigned long long>(g->rx_frames), static_cast<unsigned long long>(g->rx_dropped),
                static_cast<unsigned long long>(g->rx_starved), static_cast<unsigned long long>(g->tx_frames),
                static_cast<unsigned long long>(g->tx_dropped));
        }
        if (received < kBatch) kpi_IOSleep(1u);
    }
}

bool attach_ifnet() noexcept {
    static constexpr uint8_t kBroadcast[6] = {0xff, 0xff, 0xff, 0xff, 0xff, 0xff};
    ifnet_init_params init{};
    init.uniqueid = "rk-gmac-en0";
    init.uniqueid_len = 11u;
    init.name = "en";
    init.unit = 0u;
    init.family = kIfnetFamilyEther;
    init.type = kIftEther;
    init.output = output;
    init.demux = kpi_ether_demux;
    init.add_proto = kpi_ether_add_proto;
    init.del_proto = kpi_ether_del_proto;
    init.check_multi = kpi_ether_check_multi;
    init.framer = kpi_ether_frameout;
    init.softc = g;
    init.ioctl = ioctl;
    init.broadcast_addr = kBroadcast;
    init.broadcast_len = 6u;
    if (kpi_ifnet_allocate(&init, &g->ifp) != 0 || !g->ifp) return false;
    kpi_ifnet_set_mtu(g->ifp, 1500u);
    kpi_ifnet_set_addrlen(g->ifp, 6u);
    kpi_ifnet_set_hdrlen(g->ifp, 14u);
    kpi_ifnet_set_baudrate(g->ifp, uint64_t(g->link.speed_mbps) * 1000000ULL);
    kpi_ifnet_set_flags(g->ifp, kIffBroadcast | kIffSimplex | kIffMulticast | kIffRunning, 0xffffu);
    kpi_ifnet_set_offload(g->ifp, 0u);

    sockaddr_dl address{};
    address.sdl_len = sizeof(sockaddr_dl);
    address.sdl_family = kAfLink;
    address.sdl_type = kIftEther;
    address.sdl_alen = 6u;
    mem_copy(address.sdl_data, g->mac_address, 6u);
    if (kpi_ifnet_attach(g->ifp, &address) != 0) return false;
    kpi_bpfattach(g->ifp, kDltEn10mb, 14u);
    return true;
}

} // namespace

bool board_mac(uint8_t out_mac[6]) noexcept {
    static uint8_t cached[6];
    static bool known;
    if (!known) known = read_fdt_mac(cached);
    if (known && out_mac) mem_copy(out_mac, cached, 6u);
    return known && out_mac;
}

void *get_ifnet() noexcept {
    return g && g->online ? static_cast<void *>(g->ifp) : nullptr;
}

/* Every failure leaves the machine without en0 and otherwise untouched; memory is not given back, as there is
 * no second attempt. */
bool register_ethernet() noexcept {
    if (g) return g->online;
    update_ethernet_stub_link(false, 0u);
    g = static_cast<Driver *>(kpi_IOMallocData(sizeof(Driver)));
    if (!g) return false;
    mem_zero(g, sizeof(Driver));
    g->tx_lock = kpi_IOLockAlloc();
    if (!g->tx_lock || !board_mac(g->mac_address)) {
        klog("[RK-GMAC] no MAC address from U-Boot: no en0\n");
        return false;
    }
    if (!g->mac.map(kMacBase, 0x10000u) || !g->grf.map(kPhpGrfBase, 0x1000u) ||
        !g->cru.map(kCruBase, 0x1000u))
        return false;
    if (!start_hardware() || !find_phy() || !setup_rings()) {
        klog("[RK-GMAC] MAC, PHY or ring setup failed: no en0\n");
        return false;
    }
    g->link = {false, 0u, false};
    if (!attach_ifnet()) {
        klog("[RK-GMAC] macOS refused the interface\n");
        return false;
    }
    g->running = true;
    g->online = true;
    poll_link();
    if (!kpi_IOCreateThread(worker, nullptr)) {
        klog("[RK-GMAC] no worker thread: nothing will be received\n");
        return false;
    }
    klog("[RK-GMAC] en0 online (polled, no offloads)\n");
    return true;
}

} // namespace malum::eth
