#!/usr/bin/env python3
"""Serialize FastRPC listener reverse calls with DSP process teardown."""

from __future__ import annotations

import pathlib
import sys

root = pathlib.Path(sys.argv[1])
listener = root / "src/listener_android.c"
header = root / "inc/listener_android.h"
user = root / "src/fastrpc_apps_user.c"

lt = listener.read_text(encoding="utf-8")
ht = header.read_text(encoding="utf-8")
ut = user.read_text(encoding="utf-8")
if "listener_android_domain_request_stop" in lt and "listener_android_domain_request_stop" in ht and "listener_android_domain_request_stop" in ut:
    print("already patched")
    raise SystemExit(0)

old = "typedef struct {\n  pthread_t thread;\n  int eventfd;\n"
new = (
    "typedef struct {\n"
    "  pthread_t thread;\n"
    "  int eventfd;\n"
    "  pthread_mutex_t state_mut;\n"
    "  pthread_cond_t state_cond;\n"
    "  int sync_initialized;\n"
    "  int in_flight;\n"
    "  int stop_requested;\n"
)
if old not in lt:
    raise SystemExit("listener_config definition not found")
lt = lt.replace(old, new, 1)

old = "  do {\n  invoke:\n"
new = (
    "  do {\n"
    "    pthread_mutex_lock(&me->state_mut);\n"
    "    if (me->stop_requested) {\n"
    "      pthread_mutex_unlock(&me->state_mut);\n"
    "      goto bail;\n"
    "    }\n"
    "    pthread_mutex_unlock(&me->state_mut);\n"
    "  invoke:\n"
)
if old not in lt:
    raise SystemExit("listener loop start not found")
lt = lt.replace(old, new, 1)

old = (
    "    result = mod_table_invoke(handle, sc, args);\n"
    "    if (result && is_process_exiting(domain))\n"
)
new = (
    "    pthread_mutex_lock(&me->state_mut);\n"
    "    me->in_flight = 1;\n"
    "    pthread_mutex_unlock(&me->state_mut);\n"
    "    result = mod_table_invoke(handle, sc, args);\n"
    "    pthread_mutex_lock(&me->state_mut);\n"
    "    me->in_flight = 0;\n"
    "    pthread_cond_broadcast(&me->state_cond);\n"
    "    pthread_mutex_unlock(&me->state_mut);\n"
    "    if (result && is_process_exiting(domain))\n"
)
if old not in lt:
    raise SystemExit("mod_table invocation block not found")
lt = lt.replace(old, new, 1)

old = "void listener_android_domain_deinit(int domain) {\n"
new = '''void listener_android_domain_request_stop(int domain) {
  listener_config *me = NULL;

  GET_HASH_NODE(listener_config, domain, me);
  if (!me || !me->thread)
    return;

  pthread_mutex_lock(&me->state_mut);
  me->stop_requested = 1;
  while (me->in_flight)
    pthread_cond_wait(&me->state_cond, &me->state_mut);
  pthread_mutex_unlock(&me->state_mut);
}

void listener_android_domain_deinit(int domain) {
  listener_config *me = NULL;

  GET_HASH_NODE(listener_config, domain, me);
  if (!me)
    return;

  pthread_mutex_lock(&me->state_mut);
  me->stop_requested = 1;
  pthread_cond_broadcast(&me->state_cond);
  pthread_mutex_unlock(&me->state_mut);
  if (me->thread) {
    pthread_join(me->thread, 0);
    me->thread = 0;
  }
  me->adsp_listener1_handle = INVALID_HANDLE;
  if (me->eventfd != -1) {
    close(me->eventfd);
    FARF(RUNTIME_RPC_HIGH, "Closed Listener event_fd %d for domain %d\\n",
         me->eventfd, domain);
    me->eventfd = -1;
  }
}
'''
old_deinit = '''void listener_android_domain_deinit(int domain) {
  listener_config *me = NULL;

  GET_HASH_NODE(listener_config, domain, me);
  if (!me)
    return;

  FARF(RUNTIME_RPC_HIGH, "fastrpc listener joining to exit");
  if (me->thread) {
    pthread_join(me->thread, 0);
    me->thread = 0;
  }
  FARF(RUNTIME_RPC_HIGH, "fastrpc listener joined");
  me->adsp_listener1_handle = INVALID_HANDLE;
  if (me->eventfd != -1) {
    close(me->eventfd);
    FARF(RUNTIME_RPC_HIGH, "Closed Listener event_fd %d for domain %d\\n",
         me->eventfd, domain);
    me->eventfd = -1;
  }
}
'''
if old_deinit not in lt:
    raise SystemExit("listener domain_deinit body not found")
lt = lt.replace(old_deinit, new, 1)

old = '''  if (!me) {
    ALLOC_AND_ADD_NEW_NODE_TO_TABLE(listener_config, domain, me);
  }
  me->eventfd = -1;
'''
new = '''  if (!me) {
    ALLOC_AND_ADD_NEW_NODE_TO_TABLE(listener_config, domain, me);
  }
  if (!me->sync_initialized) {
    VERIFYC(0 == pthread_mutex_init(&me->state_mut, NULL), AEE_EFAILED);
    VERIFYC(0 == pthread_cond_init(&me->state_cond, NULL), AEE_EFAILED);
    me->sync_initialized = 1;
  }
  me->in_flight = 0;
  me->stop_requested = 0;
  me->eventfd = -1;
'''
if old not in lt:
    raise SystemExit("listener domain_init sync insertion point not found")
lt = lt.replace(old, new, 1)

needle = "void listener_android_domain_deinit(int domain);\n"
if needle not in ht:
    raise SystemExit("listener header declaration not found")
ht = ht.replace(needle, "void listener_android_domain_request_stop(int domain);\n" + needle, 1)

old = '''    FASTRPC_ATRACE_BEGIN_L("%s called for handle 0x%x, domain %d, dev %d",
                           __func__, handle, domain, olddev);

    handle = get_adsp_current_process1_handle(domain);
'''
new = '''    FASTRPC_ATRACE_BEGIN_L("%s called for handle 0x%x, domain %d, dev %d",
                           __func__, handle, domain, olddev);

    /*
     * Let the reverse-call listener finish any in-flight buffer unmap before
     * requesting DSP process exit. DSP exit invalidates all remote mappings;
     * issuing a late unmap after that produces a misleading FastRPC error.
     */
    listener_android_domain_request_stop(domain);
    handle = get_adsp_current_process1_handle(domain);
'''
if old not in ut:
    raise SystemExit("domain_deinit insertion point not found")
ut = ut.replace(old, new, 1)

listener.write_text(lt, encoding="utf-8")
header.write_text(ht, encoding="utf-8")
user.write_text(ut, encoding="utf-8")
print("patched listener shutdown ordering")