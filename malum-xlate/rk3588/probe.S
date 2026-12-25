/* Boot probe for the Orange Pi 5: an arm64 Image that U-Boot's booti loads, printing on UART2 the values the
 * Malum boot chain depends on. It writes nothing but the UART data register, then waits.
 *
 * Entry contract (Linux arm64 boot protocol): MMU off, x0 = FDT. All addressing is PC-relative. */

#ifndef UART2 /* tests/test_opi5_firmware.py points these at what QEMU models */
#define UART2 0xfeb50000 /* DW 8250, 32-bit registers; U-Boot has set the baud rate */
#endif
#ifndef GICD
#define GICD 0xfe600000
#endif
    .equ UART_THR,  0x00
    .equ UART_LSR,  0x14
    .equ LSR_THRE,  5

    .macro report name, reg
    adr     x0, \name
    bl      puts
    mrs     x0, \reg
    bl      puthex
    .endm

    .text
    .global _start
_start:
    b       start
    .word   0
    .quad   0                       /* text_offset */
    .quad   _end - _start           /* image_size */
    .quad   0x0a                    /* little-endian, 4 KiB pages, anywhere in RAM */
    .quad   0, 0, 0
    .ascii  "ARM\x64"
    .word   0

start:
    mov     x19, x0
    msr     daifset, #0xf
    adr     x0, banner
    bl      puts
    adr     x0, name_fdt
    bl      puts
    mov     x0, x19
    bl      puthex
    report  name_el, CurrentEL
    report  name_midr, midr_el1
    report  name_mpidr, mpidr_el1
    report  name_cntfrq, cntfrq_el0
    report  name_mmfr0, id_aa64mmfr0_el1
    report  name_pfr0, id_aa64pfr0_el1
    adr     x0, name_gicd
    bl      puts
    ldr     x1, =GICD
    ldr     w0, [x1]
    bl      puthex
    adr     x0, done
    bl      puts
1:  wfe
    b       1b

/* x0 = NUL-terminated string. Clobbers x0-x3. */
puts:
    ldr     x2, =UART2
1:  ldrb    w1, [x0], #1
    cbz     w1, 3f
2:  ldr     w3, [x2, #UART_LSR]
    tbz     w3, #LSR_THRE, 2b
    str     w1, [x2, #UART_THR]
    b       1b
3:  ret

/* x0 = value, printed as 16 hex digits and a newline. Clobbers x0-x6. */
puthex:
    mov     x4, x0
    mov     x6, x30
    mov     w5, #60
1:  lsr     x1, x4, x5
    and     w1, w1, #0xf
    adr     x0, digits
    ldrb    w1, [x0, w1, uxtw]
    adr     x0, one
    strb    w1, [x0]
    bl      puts
    subs    w5, w5, #4
    b.ge    1b
    adr     x0, newline
    bl      puts
    ret     x6

    .ltorg
digits:      .ascii "0123456789abcdef"
banner:      .asciz "\r\n[opi5-probe] running\r\n"
name_fdt:    .asciz "fdt           0x"
name_el:     .asciz "CurrentEL     0x"
name_midr:   .asciz "MIDR_EL1      0x"
name_mpidr:  .asciz "MPIDR_EL1     0x"
name_cntfrq: .asciz "CNTFRQ_EL0    0x"
name_mmfr0:  .asciz "ID_AA64MMFR0  0x"
name_pfr0:   .asciz "ID_AA64PFR0   0x"
name_gicd:   .asciz "GICD_CTLR     0x"
done:        .asciz "[opi5-probe] done\r\n"
newline:     .asciz "\r\n"
one:         .byte 0, 0
    .balign 8
_end:
