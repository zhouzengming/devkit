// SPDX-License-Identifier: GPL-2.0-only
/*
 * qcom-fv-gdm-atfork.c - Prevent post-fork GObject SIGNAL_LOCK futex deadlock
 * in Ubuntu 26.04 gdm-session-worker (gdm3 50.x).
 *
 * Root cause:
 *   gdm-session-worker is multi-threaded (main thread + GDBus worker thread).
 *   Right after emitting GObject property notifications (which lock libgobject's
 *   global g_signal_mutex on the GDBus thread), gdm_session_worker_start_session()
 *   calls fork(). Inside the single-threaded forked child (before execve()),
 *   Ubuntu's env.d loader calls:
 *     g_file_new_for_path("/usr/share/gdm/env.d")
 *     g_file_enumerate_children(...)
 *     g_object_unref(...) -> g_signal_handlers_destroy() -> SIGNAL_LOCK()
 *   If the GDBus thread held g_signal_mutex across fork(), the child deadlocks
 *   forever in FUTEX_WAIT_PRIVATE, leaving an empty "State: active" Wayland
 *   session in systemd-logind that blocks all subsequent RDP/local logins.
 *
 * Fix:
 *   Activate ONLY inside gdm-session-worker (and immediately unset LD_PRELOAD so
 *   no PAM helper or user session process inherits this shim). In the post-fork
 *   single-threaded child (about to execve() in <1ms), short-circuit missing
 *   env.d directories via async-signal-safe access(2) and skip g_object_unref()
 *   dispose so GObject global locks are never acquired after fork().
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef void *(*fn_g_file_new_for_path_t)(const char *path);
typedef void *(*fn_g_file_enumerate_children_t)(void *file, const char *attrs,
                                                int flags, void *cancellable,
                                                void **error);
typedef void (*fn_g_object_unref_t)(void *object);

static fn_g_file_new_for_path_t real_g_file_new_for_path;
static fn_g_file_enumerate_children_t real_g_file_enumerate_children;
static fn_g_object_unref_t real_g_object_unref;

static volatile int in_forked_worker_child;
static int dummy_gfile_sentinel;

static void on_worker_fork_child(void)
{
    in_forked_worker_child = 1;
}

static void strip_self_from_ld_preload(void)
{
    const char *cur = getenv("LD_PRELOAD");
    if (!cur || !*cur)
        return;
    if (strcmp(cur, "/usr/local/lib/qcom-fv-gdm-atfork.so") == 0) {
        unsetenv("LD_PRELOAD");
        return;
    }
    /* Preserve any other preload entries if present */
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
        if (strstr(tok, "qcom-fv-gdm-atfork.so"))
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
static void qcom_fv_gdm_atfork_init(void)
{
    real_g_file_new_for_path =
        (fn_g_file_new_for_path_t)dlsym(RTLD_NEXT, "g_file_new_for_path");
    real_g_file_enumerate_children =
        (fn_g_file_enumerate_children_t)dlsym(RTLD_NEXT, "g_file_enumerate_children");
    real_g_object_unref =
        (fn_g_object_unref_t)dlsym(RTLD_NEXT, "g_object_unref");

    const char *prog = program_invocation_short_name;
    if (prog && strcmp(prog, "gdm-session-worker") == 0) {
        strip_self_from_ld_preload();
        pthread_atfork(NULL, NULL, on_worker_fork_child);
    } else if (!prog || strcmp(prog, "gdm3") != 0) {
        strip_self_from_ld_preload();
    }
}

void *g_file_new_for_path(const char *path)
{
    if (in_forked_worker_child && path && access(path, R_OK) != 0)
        return &dummy_gfile_sentinel;
    if (!real_g_file_new_for_path)
        real_g_file_new_for_path =
            (fn_g_file_new_for_path_t)dlsym(RTLD_NEXT, "g_file_new_for_path");
    return real_g_file_new_for_path ? real_g_file_new_for_path(path) : NULL;
}

void *g_file_enumerate_children(void *file, const char *attrs, int flags,
                                void *cancellable, void **error)
{
    if (file == &dummy_gfile_sentinel)
        return NULL;
    if (!real_g_file_enumerate_children)
        real_g_file_enumerate_children =
            (fn_g_file_enumerate_children_t)dlsym(RTLD_NEXT, "g_file_enumerate_children");
    return real_g_file_enumerate_children
               ? real_g_file_enumerate_children(file, attrs, flags, cancellable, error)
               : NULL;
}

void g_object_unref(void *object)
{
    if (object == &dummy_gfile_sentinel || in_forked_worker_child)
        return;
    if (!real_g_object_unref)
        real_g_object_unref =
            (fn_g_object_unref_t)dlsym(RTLD_NEXT, "g_object_unref");
    if (real_g_object_unref)
        real_g_object_unref(object);
}
