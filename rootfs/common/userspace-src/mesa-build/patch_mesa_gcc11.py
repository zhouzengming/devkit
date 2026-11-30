#!/usr/bin/env python3
"""Use equivalent field assignments for GCC 11's anonymous-union initializer bug."""

import difflib
from pathlib import Path
import re
import sys

root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path('/data/fv01-build/gpu-userspace-20261107')
path = root / 'mesa-24.3.4/src/freedreno/vulkan/tu_rmv.cc'
before = path.read_text()
marker = '// FV01 GCC11: initialize RMV union members with field assignments.'
if marker in before:
    print('MESA_GCC11_PATCH_ALREADY_PRESENT')
    raise SystemExit(0)

pattern = re.compile(r'   struct vk_rmv_resource_create_token token = \{\n(.*?)\n   \};', re.S)


def replace(match):
    output = [marker, '   struct vk_rmv_resource_create_token token = {};']
    member = ''
    for line in match[1].splitlines():
        value = line.strip()
        if value.startswith('/*') or value.startswith('*'):
            output.append('   ' + value)
            continue
        start = re.fullmatch(r'\.(\w+) = \{', value)
        if start:
            if member:
                raise ValueError('Unexpected additional nesting')
            member = start[1] + '.'
            continue
        if value == '},':
            member = ''
            continue
        if not value.endswith(','):
            raise ValueError('Unsupported initializer line: ' + line)
        for assignment in re.split(r',\s*(?=\.\w+\s*=)', value[:-1]):
            field = re.fullmatch(r'\.(\w+)\s*=\s*(.+)', assignment)
            if not field:
                raise ValueError('Unsupported field: ' + assignment)
            output.append(f'   token.{member}{field[1]} = {field[2]};')
    if member:
        raise ValueError('Unclosed initializer')
    return '\n'.join(output)


after, count = pattern.subn(replace, before)
if count != 9:
    raise SystemExit(f'Expected nine RMV initializers, found {count}')
backup = path.with_name(path.name + '.pre-fv01-gcc11')
if backup.exists():
    raise SystemExit('Source backup already exists; inspect before modifying')
backup.write_text(before)
path.write_text(after)
(root / 'mesa-gcc11.patch').write_text(''.join(difflib.unified_diff(
    before.splitlines(True), after.splitlines(True), fromfile='a/tu_rmv.cc', tofile='b/tu_rmv.cc')))
print(f'MESA_GCC11_PATCH_APPLIED initializers={count}')
