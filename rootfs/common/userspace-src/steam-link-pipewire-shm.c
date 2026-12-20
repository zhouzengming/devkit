// SPDX-License-Identifier: GPL-2.0-only
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <pipewire/stream.h>
#include <spa/param/format.h>
#include <spa/pod/iter.h>

#define MAX_FORMATS 64

static void __attribute__((constructor)) clear_inherited_preload(void)
{
    const char *previous = getenv("DEVKIT_STEAM_LINK_PREVIOUS_PRELOAD");
    /* Keep the capture library out of game and helper process environments. */
    if (!previous || strcmp(program_invocation_short_name, "steam") != 0)
        return;
    if (*previous)
        setenv("LD_PRELOAD", previous, 1);
    else
        unsetenv("LD_PRELOAD");
    unsetenv("DEVKIT_STEAM_LINK_PREVIOUS_PRELOAD");
}

static bool from_steam_ui(void *return_address)
{
    Dl_info info;
    if (!dladdr(return_address, &info) || !info.dli_fname)
        return false;
    const char *name = strrchr(info.dli_fname, '/');
    return strcmp(name ? name + 1 : info.dli_fname, "steamui.so") == 0;
}

/* Keep the client's own shared-memory alternative for a raw video stream. */
static int video_format(const struct spa_pod *pod)
{
    if (!pod || !spa_pod_is_object(pod) ||
        SPA_POD_OBJECT_TYPE(pod) != SPA_TYPE_OBJECT_Format ||
        SPA_POD_OBJECT_ID(pod) != SPA_PARAM_EnumFormat)
        return 0;
    const struct spa_pod_prop *media = spa_pod_find_prop(pod, NULL, SPA_FORMAT_mediaType);
    const struct spa_pod_prop *subtype = spa_pod_find_prop(pod, NULL, SPA_FORMAT_mediaSubtype);
    uint32_t type_id, subtype_id;
    if (!media || !subtype || spa_pod_get_id(&media->value, &type_id) < 0 ||
        spa_pod_get_id(&subtype->value, &subtype_id) < 0 ||
        type_id != SPA_MEDIA_TYPE_video || subtype_id != SPA_MEDIA_SUBTYPE_raw)
        return 0;
    return spa_pod_find_prop(pod, NULL, SPA_FORMAT_VIDEO_modifier) ? 2 : 1;
}

static uint32_t keep_shared_memory(const struct spa_pod **params, uint32_t n_params,
                                   const struct spa_pod **filtered)
{
    uint32_t i, kept = 0;
    bool has_shm = false;
    if (!params || n_params > MAX_FORMATS)
        return n_params;
    for (i = 0; i < n_params; ++i) {
        int format = video_format(params[i]);
        if (format == 1)
            has_shm = true;
        if (format != 2)
            filtered[kept++] = params[i];
    }
    if (!has_shm || kept == n_params)
        return n_params;
    static atomic_uint reports;
    if (atomic_fetch_add_explicit(&reports, 1, memory_order_relaxed) < 8)
        fprintf(stderr, "DevKit Steam Link: retained %u/%u capture parameters (SHM video)\n",
                kept, n_params);
    return kept;
}

static void *original_pipewire_symbol(const char *name)
{
    /* steamui loads this dependency into a local dynamic-linker scope. */
    void *handle = dlopen("libpipewire-0.3.so.0", RTLD_LAZY | RTLD_NOLOAD);
    if (!handle)
        return NULL;
    void *symbol = dlsym(handle, name);
    dlclose(handle);
    return symbol;
}

int pw_stream_connect(struct pw_stream *stream, enum pw_direction direction, uint32_t target_id,
                      enum pw_stream_flags flags, const struct spa_pod **params, uint32_t n_params)
{
    int (*next)(struct pw_stream *, enum pw_direction, uint32_t, enum pw_stream_flags,
                const struct spa_pod **, uint32_t) = original_pipewire_symbol("pw_stream_connect");
    if (!next)
        return -ENOSYS;
    if (direction == PW_DIRECTION_INPUT && from_steam_ui(__builtin_return_address(0))) {
        const struct spa_pod *filtered[MAX_FORMATS];
        uint32_t kept = keep_shared_memory(params, n_params, filtered);
        if (kept != n_params)
            return next(stream, direction, target_id, flags, filtered, kept);
    }
    return next(stream, direction, target_id, flags, params, n_params);
}

int pw_stream_update_params(struct pw_stream *stream, const struct spa_pod **params, uint32_t n_params)
{
    int (*next)(struct pw_stream *, const struct spa_pod **, uint32_t) =
        original_pipewire_symbol("pw_stream_update_params");
    if (!next)
        return -ENOSYS;
    if (from_steam_ui(__builtin_return_address(0))) {
        const struct spa_pod *filtered[MAX_FORMATS];
        uint32_t kept = keep_shared_memory(params, n_params, filtered);
        if (kept != n_params)
            return next(stream, filtered, kept);
    }
    return next(stream, params, n_params);
}
