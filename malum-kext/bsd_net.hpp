#pragma once
/* Darwin's BSD networking constants and structures, as the Ethernet drivers need them. */

#include <stdint.h>

namespace malum::eth {

/* Darwin BSD networking constants (verified against xnu-11215.1.10) */
inline constexpr uint32_t kIftEther = 6u;
inline constexpr uint32_t kIfnetFamilyEther = 2u;
inline constexpr uint32_t kDltEn10mb = 1u;
inline constexpr uint8_t kAfLink = 18u;
inline constexpr uint16_t kIffUp = 0x0001u;
inline constexpr uint16_t kIffBroadcast = 0x0002u;
inline constexpr uint16_t kIffRunning = 0x0040u;
inline constexpr uint16_t kIffPromisc = 0x0100u;
inline constexpr uint16_t kIffSimplex = 0x0800u;
inline constexpr uint16_t kIffMulticast = 0x8000u;
inline constexpr uint32_t kMbufDontWait = 1u;
/* Darwin ARM64 SIOC* ioctl codes */
inline constexpr unsigned long kSiocSifFlags = 0x80206910UL;    /* _IOW('i', 16, ifreq[32]) */
inline constexpr unsigned long kSiocAddMulti = 0x80206931UL;    /* _IOW('i', 49, ifreq[32]) */
inline constexpr unsigned long kSiocDelMulti = 0x80206932UL;    /* _IOW('i', 50, ifreq[32]) */
inline constexpr unsigned long kSiocSifMtu = 0x80206934UL;      /* _IOW('i', 52, ifreq[32]) */
inline constexpr unsigned long kSiocSifMedia = 0xc0206937UL;    /* _IOWR('i', 55, ifreq[32]) */
inline constexpr unsigned long kSiocGifMedia64 = 0xc0306938UL;  /* _IOWR('i', 56, ifmediareq[48]) */
inline constexpr unsigned long kSiocGifMedia32 = 0xc0286938UL;  /* _IOWR('i', 56, ifmediareq[40]) */
inline constexpr unsigned long kSiocGifXMedia64 = 0xc0306948UL; /* _IOWR('i', 72, ifmediareq[48]) */
inline constexpr unsigned long kSiocSifLladdr = 0x8020693cUL;   /* _IOW('i', 60, ifreq[32]) */

/* IFM media bits */
inline constexpr int kIfmEther = 0x00000020;
inline constexpr int kIfmAuto = 0;
inline constexpr int kIfm10T = 3;
inline constexpr int kIfm100Tx = 6;
inline constexpr int kIfm1000T = 16;
inline constexpr int kIfmFdx = 0x00100000;
inline constexpr int kIfmHdx = 0x00200000;
inline constexpr int kIfmFlow = 0x00400000;
inline constexpr int kIfmAvalid = 0x00000001;
inline constexpr int kIfmActive = 0x00000002;

struct IfMediaReq64 {
    char ifm_name[16];
    int ifm_current;
    int ifm_mask;
    int ifm_status;
    int ifm_active;
    int ifm_count;
    int _pad;
    int *ifm_ulist;
};

struct IfReqMtu {
    char ifr_name[16];
    int ifr_mtu;
};

struct IfReqLladdr {
    char ifr_name[16];
    uint8_t sa_len;
    uint8_t sa_family;
    uint8_t sa_data[14];
};

/* kern_event_msg with net_event_data, for ifnet_event() */
struct LinkEvent {
    uint32_t total_size, vendor, event_class, subclass, id, code;
    uint32_t family, unit;
    char name[16];
};
inline constexpr uint32_t kEvLinkOff = 12u, kEvLinkOn = 13u;

} // namespace malum::eth
