/* Orange Pi 5 (RK3588S) entry point for macOS 27.2.1 (vma2), hooked at bsd_init's call to _IOFindBSDRoot like
 * malum_pi5_entry.cpp. Does nothing without boot-arg malum_rk3588=1, which pack_opi5.py adds for the board. */

#include "eth_rp1_macb.hpp" /* the Ethernet interface both boards implement */
#include "nvme_bcm2712.hpp"
#include "nvram_controller.hpp"
#include "trap_census.hpp"
#include "usb_storage_rp1.hpp"
#include "vma2_kpi.hpp"
#include "xhci_rp1.hpp"

/* build_malum_kext.py hooks this name on every board. */
extern "C" int malum_pi5_before_find_bsd_root(char *rootName, unsigned int rootNameSize, uint32_t *rootDev,
                                              uint32_t *flags) {
    static bool s_initialized = false;
    static bool s_active = false;
    if (!s_initialized) {
        s_initialized = true;
        int on = 0;
        if (kpi_PE_parse_boot_argn("malum_rk3588", &on, sizeof(on)) && on == 1) {
            s_active = true;
            (void)malum::trap_census::configure_shim(); /* before userland starts */
            (void)malum::trap_census::start();          /* only with boot-arg malum_trapstat */
            const bool nvme = malum::nvme::register_nvme();
            malum::klog("[MALUM-RK3588] NVMe %s\n", nvme ? "online" : "unavailable");
            malum::nvram::register_controller();
            malum::eth::register_timesync_ethernet_stub();
            const bool ethernet = malum::eth::register_ethernet();
            malum::klog("[MALUM-RK3588] Ethernet %s\n", ethernet ? "online" : "unavailable");
            const bool usb = malum::xhci::register_usb();
            malum::klog("[MALUM-RK3588] USB %s\n", usb ? "online" : "unavailable");
        }
    }
    const int status = kpi_IOFindBSDRoot(rootName, rootNameSize, rootDev, flags);
    if (s_active) {
        malum::usb_stor::root_device_resolved();
        malum::nvme::root_device_resolved();
        if (status == 0 && rootName && rootNameSize) malum::nvram::root_device_resolved(rootName);
    }
    return status;
}
