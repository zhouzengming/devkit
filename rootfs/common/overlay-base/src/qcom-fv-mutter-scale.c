// SPDX-License-Identifier: GPL-2.0-only
/*
 * qcom-fv-mutter-scale.c - Expose < 100% Wayland fractional display scales
 * (75% -> 1065x639, 80% -> 1000x600) alongside the native 100% (800x480)
 * default on physical 800x480 panels (such as the 7-inch Raspberry Pi MIPI
 * DSI touch display on FV01) in Ubuntu 26.04 GNOME Shell / Mutter 50.
 *
 * Why 160.0f / 213.0f (~0.7511737f) for 75%:
 *   1. Mutter's logical monitor validator requires both physical_width / scale
 *      and physical_height / scale to be exact integers ("Scaled logical
 *      monitor size is fractional"). Exact 0.75 fails 800 / 0.75 = 1066.667,
 *      whereas 160 / 213 divides 800x480 into an exact 5:3 integer desktop of
 *      1065x639 (+77.3% desktop area).
 *   2. Wayland wp_fractional_scale_v1 quantizes preferred_scale in 1/120ths:
 *      round((160 / 213) * 120) = 90 -> 90 / 120 = 0.75 exact in GTK4, Qt6,
 *      and Google Chrome Ozone-Wayland (devicePixelRatio = 0.75), while GNOME
 *      Settings -> Displays renders the scale button label as "75 %".
 *   3. Native 100% (1.0 -> 800x480 pixel-perfect) remains the default
 *      preferred scale; users can opt into 75% or 80% at any time in GNOME
 *      Settings -> Displays.
 *   4. Virtual monitors (GNOME Remote Desktop / RDP) and external HDMI/DP
 *      resolutions (720p/1080p/2K/4K) remain 100% untouched.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#define FV_LAYOUT_MODE_LOGICAL 1
#define FV_SCALE_75 (160.0f / 213.0f)
#define FV_SCALE_80 (0.8f)

typedef unsigned long GType;
typedef void (*GClassInitFunc)(void *g_class, void *class_data);
typedef GType (*fn_g_type_register_static_simple_t)(
    GType parent_type, const char *type_name, unsigned int class_size,
    GClassInitFunc class_init, unsigned int instance_size,
    void *instance_init, int flags);

typedef void *(*fn_g_malloc0_t)(size_t n_bytes);
typedef void (*fn_g_free_t)(void *mem);
typedef void (*fn_mode_get_res_t)(void *mode, int *width, int *height);
typedef int (*fn_mon_is_virtual_t)(void *monitor);

typedef float *(*vfunc_calc_supported_scales_t)(
    void *manager, int layout_mode, void *monitor, void *mode,
    int *n_supported_scales);

static int active_in_gnome_shell;
static int allow_virtual_800x480;
static unsigned int saved_native_class_size;
static GClassInitFunc real_native_class_init;

static fn_g_malloc0_t p_g_malloc0;
static fn_g_free_t p_g_free;
static fn_mode_get_res_t p_mode_get_res;
static fn_mon_is_virtual_t p_mon_is_virtual;

static vfunc_calc_supported_scales_t real_calc_supported_scales;

static void strip_self_from_ld_preload(void)
{
    const char *cur = getenv("LD_PRELOAD");
    if (!cur || !*cur)
        return;
    if (strcmp(cur, "/usr/local/lib/qcom-fv-mutter-scale.so") == 0) {
        unsetenv("LD_PRELOAD");
        return;
    }
    char *copy = strdup(cur);
    if (!copy)
        return;
    char *out = calloc(1, strlen(cur) + 1);
    if (!out) {
        free(copy);
        return;
    }
    char *saveptr = NULL;
    for (char *tok = strtok_r(copy, " :", &saveptr); tok;
         tok = strtok_r(NULL, " :", &saveptr)) {
        if (strstr(tok, "qcom-fv-mutter-scale.so"))
            continue;
        if (*out)
            strcat(out, ":");
        strcat(out, tok);
    }
    if (*out)
        setenv("LD_PRELOAD", out, 1);
    else
        unsetenv("LD_PRELOAD");
    free(out);
    free(copy);
}

__attribute__((constructor))
static void qcom_fv_mutter_scale_init(void)
{
    const char *prog = program_invocation_short_name;
    if (prog && strcmp(prog, "gnome-shell") == 0) {
        active_in_gnome_shell = 1;
        const char *av = getenv("QCOM_FV_SCALE_ALLOW_VIRTUAL");
        allow_virtual_800x480 = (av && strcmp(av, "1") == 0);
    }
    /*
     * Always strip ourselves from LD_PRELOAD before main() runs so neither
     * systemd --user / dbus activation environments nor desktop apps launched
     * by gnome-shell inherit LD_PRELOAD.
     */
    strip_self_from_ld_preload();
}

static float abs_diff(float a, float b)
{
    return (a >= b) ? (a - b) : (b - a);
}

static int is_eligible_800x480_panel(int layout_mode, void *monitor, void *mode)
{
    if (layout_mode != FV_LAYOUT_MODE_LOGICAL || !mode || !p_mode_get_res)
        return 0;
    if (!allow_virtual_800x480 && p_mon_is_virtual && monitor &&
        p_mon_is_virtual(monitor))
        return 0;
    int w = 0, h = 0;
    p_mode_get_res(mode, &w, &h);
    return (w == 800 && h == 480);
}

static float *hooked_calc_supported_scales(void *manager, int layout_mode,
                                           void *monitor, void *mode,
                                           int *n_supported_scales)
{
    int orig_n = 0;
    float *orig_s = real_calc_supported_scales(manager, layout_mode, monitor,
                                               mode, &orig_n);
    if (!is_eligible_800x480_panel(layout_mode, monitor, mode) ||
        !orig_s || orig_n < 0 || !p_g_malloc0 || !p_g_free) {
        if (n_supported_scales)
            *n_supported_scales = orig_n;
        return orig_s;
    }

    const float extra[2] = { FV_SCALE_75, FV_SCALE_80 };
    float *out = (float *)p_g_malloc0(sizeof(float) * (size_t)(orig_n + 2));
    if (!out) {
        if (n_supported_scales)
            *n_supported_scales = orig_n;
        return orig_s;
    }

    int out_n = 0;
    out[out_n++] = extra[0];
    out[out_n++] = extra[1];
    for (int i = 0; i < orig_n; i++) {
        if (abs_diff(orig_s[i], extra[0]) < 1e-4f ||
            abs_diff(orig_s[i], extra[1]) < 1e-4f)
            continue;
        out[out_n++] = orig_s[i];
    }

    p_g_free(orig_s);
    if (n_supported_scales)
        *n_supported_scales = out_n;
    return out;
}

#if defined(__aarch64__)
static uintptr_t strip_pac(const void *ptr)
{
    return (uintptr_t)__builtin_extract_return_addr((void *)ptr);
}

static uintptr_t find_tail_or_direct_call_target(uintptr_t fn_addr,
                                                 const void *expected_fbase)
{
    if (!fn_addr || (fn_addr & 3U) != 0)
        return 0;
    Dl_info dli;
    if (!dladdr((const void *)fn_addr, &dli) || dli.dli_fbase != expected_fbase)
        return 0;

    const uint32_t *code = (const uint32_t *)fn_addr;
    for (unsigned int k = 0; k < 24; k++) {
        uint32_t insn = code[k];
        /* Unconditional B (0x14000000) or BL (0x94000000) */
        if ((insn & 0x7c000000U) == 0x14000000U) {
            int32_t imm26 = (int32_t)(insn & 0x03ffffffU);
            if (imm26 & 0x02000000)
                imm26 -= 0x04000000;
            uintptr_t pc = fn_addr + (uintptr_t)k * 4U;
            return (uintptr_t)((intptr_t)pc + (intptr_t)imm26 * 4);
        }
        /* RET / RETAA / RETAB */
        if ((insn & 0xfffffc1fU) == 0xd65f0000U ||
            insn == 0xd65f0bffU || insn == 0xd65f0fffU)
            break;
    }
    return 0;
}
#endif

static void hooked_native_class_init(void *g_class, void *class_data)
{
    real_native_class_init(g_class, class_data);

#if defined(__aarch64__)
    p_g_malloc0 = (fn_g_malloc0_t)dlsym(RTLD_DEFAULT, "g_malloc0");
    p_g_free = (fn_g_free_t)dlsym(RTLD_DEFAULT, "g_free");
    p_mode_get_res = (fn_mode_get_res_t)dlsym(
        RTLD_DEFAULT, "meta_monitor_mode_get_resolution");
    p_mon_is_virtual = (fn_mon_is_virtual_t)dlsym(
        RTLD_DEFAULT, "meta_monitor_is_virtual");

    void *sym_supported = dlsym(
        RTLD_DEFAULT, "meta_monitor_calculate_supported_scales");
    if (!p_g_malloc0 || !p_g_free || !p_mode_get_res || !sym_supported)
        return;

    Dl_info mutter_dli;
    if (!dladdr(sym_supported, &mutter_dli) || !mutter_dli.dli_fbase)
        return;

    uintptr_t tgt_supported = strip_pac(sym_supported);

    void **vt = (void **)g_class;
    unsigned int n_slots = saved_native_class_size / (unsigned int)sizeof(void *);
    for (unsigned int i = 16; i < n_slots; i++) {
        if (!vt[i])
            continue;
        uintptr_t callee = find_tail_or_direct_call_target(
            strip_pac(vt[i]), mutter_dli.dli_fbase);
        if (callee == tgt_supported && !real_calc_supported_scales) {
            real_calc_supported_scales = (vfunc_calc_supported_scales_t)vt[i];
            vt[i] = (void *)hooked_calc_supported_scales;
            break;
        }
    }
#endif
}

GType g_type_register_static_simple(GType parent_type, const char *type_name,
                                    unsigned int class_size,
                                    GClassInitFunc class_init,
                                    unsigned int instance_size,
                                    void *instance_init, int flags)
{
    static fn_g_type_register_static_simple_t orig;
    if (!orig)
        orig = (fn_g_type_register_static_simple_t)dlsym(
            RTLD_NEXT, "g_type_register_static_simple");

    if (active_in_gnome_shell && type_name && class_init &&
        strcmp(type_name, "MetaMonitorManagerNative") == 0) {
        real_native_class_init = class_init;
        saved_native_class_size = class_size;
        return orig(parent_type, type_name, class_size,
                    hooked_native_class_init, instance_size,
                    instance_init, flags);
    }
    return orig(parent_type, type_name, class_size, class_init,
                instance_size, instance_init, flags);
}
