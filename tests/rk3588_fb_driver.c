/* rk3588_fb.h against a device tree built here, then against damaged copies of it. */
#include <stdio.h>
#include <string.h>

#include "../malum-xlate/rk3588_fb.h"

#define CHECK(cond)                                                                                          \
    do {                                                                                                     \
        if (!(cond)) {                                                                                       \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);                                  \
            return 1;                                                                                        \
        }                                                                                                    \
    } while (0)

static uint8_t tree[1024], strings[256], blob[2048];
static uint32_t tree_len, strings_len;

static void be32(uint8_t *p, uint32_t v) {
    p[0] = v >> 24, p[1] = v >> 16, p[2] = v >> 8, p[3] = v;
}
static void word(uint32_t v) {
    be32(tree + tree_len, v);
    tree_len += 4;
}
static void node(const char *name) {
    word(1);
    memcpy(tree + tree_len, name, strlen(name) + 1);
    tree_len = (tree_len + (uint32_t)strlen(name) + 4) & ~3u;
}
static void prop(const char *name, const void *value, uint32_t len) {
    word(3);
    word(len);
    word(strings_len);
    memcpy(strings + strings_len, name, strlen(name) + 1);
    strings_len += (uint32_t)strlen(name) + 1;
    memcpy(tree + tree_len, value, len);
    tree_len = (tree_len + len + 3) & ~3u;
}
static void text(const char *name, const char *value) {
    prop(name, value, (uint32_t)strlen(value) + 1);
}
static void number(const char *name, uint32_t value) {
    uint8_t cell[4];
    be32(cell, value);
    prop(name, cell, 4);
}

static void build(uint32_t base, const char *status, uint32_t stride) {
    uint8_t reg[16] = {0};
    be32(reg + 4, base);
    be32(reg + 12, 7680u * 1080u);
    tree_len = strings_len = 0;
    memset(tree, 0, sizeof tree);
    node("");
    node("chosen");
    text("bootargs", "x");
    word(2);
    node("framebuffer@0");
    text("compatible", "simple-framebuffer");
    text("status", status);
    text("format", "a8r8g8b8");
    prop("reg", reg, sizeof reg);
    number("width", 1920);
    number("height", 1080);
    number("stride", stride);
    word(2);
    word(2);
    word(9);
    memset(blob, 0, sizeof blob);
    be32(blob, 0xd00dfeedu);
    be32(blob + 4, 40 + tree_len + strings_len);
    be32(blob + 8, 40);
    be32(blob + 12, 40 + tree_len);
    be32(blob + 32, strings_len);
    be32(blob + 36, tree_len);
    memcpy(blob + 40, tree, tree_len);
    memcpy(blob + 40 + tree_len, strings, strings_len);
}

static int found(struct rk_framebuffer *fb) {
    return rk_fdt_framebuffer(blob, 0x40000000u, 0xdef04000u, fb);
}

int main(void) {
    struct rk_framebuffer fb;
    build(0xedf00000u, "okay", 7680);
    CHECK(found(&fb));
    CHECK(fb.base == 0xedf00000u && fb.width == 1920u && fb.height == 1080u && fb.stride == 7680u);

    build(0xedf00000u, "disabled", 7680); /* U-Boot found no display */
    CHECK(!found(&fb));
    build(0xedf00000u, "okay", 7676); /* a row shorter than its pixels */
    CHECK(!found(&fb));
    build(0xd0000000u, "okay", 7680); /* inside XNU's RAM */
    CHECK(!found(&fb));
    build(0x3ff00000u, "okay", 7680); /* runs into the image from below */
    CHECK(!found(&fb));

    build(0xedf00000u, "okay", 7680);
    blob[0] = 0;
    CHECK(!found(&fb));
    CHECK(!rk_fdt_framebuffer(0, 0, 0, &fb));
    /* Truncation at every length of the structure block, and every word of it damaged, is refused or harmless. */
    for (uint32_t cut = 0; cut < tree_len; cut += 4) {
        build(0xedf00000u, "okay", 7680);
        be32(blob + 36, cut);
        CHECK(!found(&fb) || cut > tree_len - 16);
    }
    for (uint32_t at = 0; at < tree_len; at += 4) {
        build(0xedf00000u, "okay", 7680);
        be32(blob + 40 + at, 0xfffffff0u);
        (void)found(&fb);
    }
    return 0;
}
