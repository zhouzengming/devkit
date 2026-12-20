#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Query the selected Vulkan ICD, rejecting CPU devices; no rendering claim."""
import ctypes as C
import ctypes.util
import json
import struct


class AppInfo(C.Structure):
    _fields_ = [('sType', C.c_uint32), ('pNext', C.c_void_p),
                ('pApplicationName', C.c_char_p), ('applicationVersion', C.c_uint32),
                ('pEngineName', C.c_char_p), ('engineVersion', C.c_uint32),
                ('apiVersion', C.c_uint32)]


class InstanceInfo(C.Structure):
    _fields_ = [('sType', C.c_uint32), ('pNext', C.c_void_p), ('flags', C.c_uint32),
                ('pApplicationInfo', C.POINTER(AppInfo)),
                ('enabledLayerCount', C.c_uint32), ('ppEnabledLayerNames', C.c_void_p),
                ('enabledExtensionCount', C.c_uint32), ('ppEnabledExtensionNames', C.c_void_p)]


class QueueInfo(C.Structure):
    _fields_ = [('queueFlags', C.c_uint32), ('queueCount', C.c_uint32),
                ('timestampValidBits', C.c_uint32), ('granularity', C.c_uint32 * 3)]


def check(result, operation):
    if result:
        raise RuntimeError(f'{operation}: VkResult={result}')


loader = C.CDLL(ctypes.util.find_library('vulkan') or 'libvulkan.so.1')
loader.vkCreateInstance.argtypes = [C.POINTER(InstanceInfo), C.c_void_p, C.POINTER(C.c_void_p)]
loader.vkCreateInstance.restype = C.c_int32
loader.vkEnumeratePhysicalDevices.argtypes = [C.c_void_p, C.POINTER(C.c_uint32), C.POINTER(C.c_void_p)]
loader.vkEnumeratePhysicalDevices.restype = C.c_int32
loader.vkGetPhysicalDeviceProperties.argtypes = [C.c_void_p, C.c_void_p]
loader.vkGetPhysicalDeviceQueueFamilyProperties.argtypes = [C.c_void_p, C.POINTER(C.c_uint32), C.POINTER(QueueInfo)]
loader.vkDestroyInstance.argtypes = [C.c_void_p, C.c_void_p]
app = AppInfo(0, None, b'fv01-vulkan-probe', 1, b'fv01', 1, (1 << 22) | (1 << 12))
info = InstanceInfo(1, None, 0, C.pointer(app), 0, None, 0, None)
instance = C.c_void_p()
check(loader.vkCreateInstance(C.byref(info), None, C.byref(instance)), 'vkCreateInstance')
try:
    count = C.c_uint32()
    check(loader.vkEnumeratePhysicalDevices(instance, C.byref(count), None), 'device count')
    devices = (C.c_void_p * count.value)()
    check(loader.vkEnumeratePhysicalDevices(instance, C.byref(count), devices), 'devices')
    found = False
    for device in devices:
        properties = C.create_string_buffer(4096)
        loader.vkGetPhysicalDeviceProperties(device, properties)
        api, driver, vendor, chip, kind = struct.unpack_from('5I', properties.raw)
        name = properties.raw[20:276].split(b'\0', 1)[0].decode()
        queues = C.c_uint32()
        loader.vkGetPhysicalDeviceQueueFamilyProperties(device, C.byref(queues), None)
        queue_props = (QueueInfo * queues.value)()
        loader.vkGetPhysicalDeviceQueueFamilyProperties(device, C.byref(queues), queue_props)
        hardware = vendor == 0x5143 and kind in (1, 2)
        graphics = any(q.queueFlags & 1 for q in queue_props)
        compute = any(q.queueFlags & 2 for q in queue_props)
        found |= hardware and graphics and compute
        print(json.dumps({'device': name, 'vendor_id': hex(vendor), 'device_id': hex(chip),
                          'device_type': kind, 'api_version': f'{api >> 22}.{(api >> 12) & 1023}.{api & 4095}',
                          'driver_version_raw': driver, 'hardware': hardware,
                          'graphics_queue': graphics, 'compute_queue': compute}))
    if not found:
        raise SystemExit('No Qualcomm hardware Vulkan device with graphics/compute queues')
    print('VULKAN_ENUMERATION_PASS (no workload submitted)')
finally:
    loader.vkDestroyInstance(instance, None)
