#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
import fcntl
import os
import struct

fd = os.open('/dev/dri/renderD128', os.O_RDWR | os.O_CLOEXEC)
for param, name in [(1, 'gpu_id'), (2, 'gmem_size'), (3, 'chip_id'),
                    (4, 'max_freq'), (7, 'priorities'), (16, 'highest_bank_bit')]:
    data = bytearray(struct.pack('IIQ', 0x10, param, 0))
    try:
        fcntl.ioctl(fd, 0xc0106440, data, True)
        value = struct.unpack('IIQ', data)[2]
        print(f'{name}={value} hex={value:#x}')
    except OSError as error:
        print(f'{name}: {error}')
os.close(fd)
