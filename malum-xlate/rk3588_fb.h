/* SPDX-License-Identifier: MIT */
/* The screen U-Boot set up, read from the simple-framebuffer node it adds to the device tree it starts the image
 * with (rk3588/uboot-hdmi.patch), so XNU's boot console can draw on it. U-Boot without HDMI adds no such node.
 *
 * The tree comes from outside the image: every offset and length is checked, and bytes are read one at a time
 * since EL2 runs with strict alignment. */
#pragma once
#include <stdint.h>

#define RK_FDT_MAGIC 0xd00dfeedu
#define RK_FDT_MAX_BYTES 0x200000u
#define RK_FB_MAX_SIDE 7680u

struct rk_framebuffer {
    uint64_t base;
    uint32_t width, height, stride; /* 32-bit x8r8g8b8 pixels; stride in bytes */
};

static inline uint32_t rk_be32(const uint8_t *p) {
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3];
}

/* True if the `len` bytes at `value` are exactly the string `text` with its terminator. */
static inline int rk_fdt_is(const uint8_t *value, uint32_t len, const char *text) {
    uint32_t i = 0;
    while (i < len && value[i] == (uint8_t)text[i] && text[i])
        ++i;
    return i + 1u == len && value[i] == 0u && text[i] == 0;
}

/* True if the string at strings[off], inside `size` bytes, is `name`. */
static inline int rk_fdt_name(const uint8_t *strings, uint32_t size, uint32_t off, const char *name) {
    for (uint32_t i = 0; off < size && i < size - off; ++i) {
        if (strings[off + i] != (uint8_t)name[i]) return 0;
        if (!name[i]) return 1;
    }
    return 0;
}

/* Find the enabled simple-framebuffer child of the root and check that its pixels lie outside
 * [keep_start, keep_end). Returns 1 and fills *out, or 0 if there is none to use. */
static inline int rk_fdt_framebuffer(const uint8_t *fdt, uint64_t keep_start, uint64_t keep_end,
                                     struct rk_framebuffer *out) {
    if (!fdt || rk_be32(fdt) != RK_FDT_MAGIC) return 0;
    const uint32_t total = rk_be32(fdt + 4), off_struct = rk_be32(fdt + 8), off_strings = rk_be32(fdt + 12);
    const uint32_t strings_size = rk_be32(fdt + 32), struct_size = rk_be32(fdt + 36);
    if (total < 40u || total > RK_FDT_MAX_BYTES || off_struct > total || struct_size > total - off_struct ||
        off_strings > total || strings_size > total - off_strings)
        return 0;
    const uint8_t *tree = fdt + off_struct, *strings = fdt + off_strings;

    struct rk_framebuffer fb = {0, 0, 0, 0};
    uint64_t bytes = 0;
    uint32_t depth = 0;
    int compatible = 0, enabled = 0, format = 0;
    for (uint32_t at = 0; at <= struct_size && struct_size - at >= 4u;) {
        const uint32_t token = rk_be32(tree + at);
        at += 4u;
        if (token == 1u) { /* FDT_BEGIN_NODE: a name, padded to four bytes */
            while (at < struct_size && tree[at])
                ++at;
            at = (at + 4u) & ~3u;
            if (++depth == 2u) {
                compatible = enabled = format = 0;
                fb = (struct rk_framebuffer){0, 0, 0, 0};
                bytes = 0;
            }
        } else if (token == 2u) { /* FDT_END_NODE */
            if (depth == 0u) return 0;
            if (depth-- == 2u && compatible && enabled && format) {
                if (fb.width == 0u || fb.width > RK_FB_MAX_SIDE || fb.height == 0u ||
                    fb.height > RK_FB_MAX_SIDE || fb.stride < fb.width * 4u ||
                    fb.stride > RK_FB_MAX_SIDE * 4u || bytes < (uint64_t)fb.stride * fb.height)
                    return 0;
                if (fb.base == 0u || fb.base + bytes < fb.base ||
                    (fb.base < keep_end && fb.base + bytes > keep_start))
                    return 0;
                *out = fb;
                return 1;
            }
        } else if (token == 3u) { /* FDT_PROP: length, name offset, value padded to four bytes */
            if (struct_size - at < 8u) return 0;
            const uint32_t len = rk_be32(tree + at), name = rk_be32(tree + at + 4u);
            at += 8u;
            if (len > struct_size - at) return 0;
            const uint8_t *value = tree + at;
            at += (len + 3u) & ~3u;
            if (depth != 2u) continue;
            if (rk_fdt_name(strings, strings_size, name, "compatible"))
                compatible = rk_fdt_is(value, len, "simple-framebuffer");
            else if (rk_fdt_name(strings, strings_size, name, "status"))
                enabled = rk_fdt_is(value, len, "okay");
            else if (rk_fdt_name(strings, strings_size, name, "format"))
                format = rk_fdt_is(value, len, "a8r8g8b8") || rk_fdt_is(value, len, "x8r8g8b8");
            else if (rk_fdt_name(strings, strings_size, name, "reg") && len == 16u) {
                fb.base = ((uint64_t)rk_be32(value) << 32) | rk_be32(value + 4);
                bytes = ((uint64_t)rk_be32(value + 8) << 32) | rk_be32(value + 12);
            } else if (rk_fdt_name(strings, strings_size, name, "width") && len == 4u)
                fb.width = rk_be32(value);
            else if (rk_fdt_name(strings, strings_size, name, "height") && len == 4u)
                fb.height = rk_be32(value);
            else if (rk_fdt_name(strings, strings_size, name, "stride") && len == 4u)
                fb.stride = rk_be32(value);
        } else if (token != 4u) { /* not FDT_NOP: FDT_END or junk */
            return 0;
        }
    }
    return 0;
}
