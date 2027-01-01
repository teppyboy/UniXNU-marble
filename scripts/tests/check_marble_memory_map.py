#!/usr/bin/env python3
"""Host check of marble's memory map: the UEFI descriptor table must describe every region the firmware declares."""
import re
from pathlib import Path

repo = Path(__file__).resolve().parents[2]
table = repo / 'firmware/source/Platforms/Xiaomi/marblePkg/Library/MemoryMapLib/MemoryMapLib.c'
config = repo / 'firmware/source/Binaries/marble/RawFiles/uefiplat.cfg'
env = repo / 'firmware/source/Binaries/marble/QcomPkg/Drivers/EnvDxe/EnvDxe.efi'

# EnvDxe looks the vectors region up in the firmware config and asserts its address.
assert b'ERROR: CPU Vectors region not present in cfg file !' in env.read_bytes(), 'EnvDxe no longer requires the region'
assert b'0xA7600000ULL == MemRegion.MemBase' in env.read_bytes(), 'EnvDxe no longer pins the vectors address'

descriptor = re.compile(r'\{\s*"([^"]+)",\s*(0x[0-9A-Fa-f]+),\s*(0x[0-9A-Fa-f]+),\s*(\w+),\s*(\w+),\s*(\w+),\s*(\w+),\s*(\w+)\s*\}')
regions = [(m.group(1), int(m.group(2), 16), int(m.group(3), 16), m.groups()[3:]) for m in
           descriptor.finditer(table.read_text())]
assert regions, 'no memory regions parsed'

declared = {}
in_map = False
for line in config.read_text().splitlines():
    line = line.strip()
    if line.startswith('['):
        in_map = line == '[MemoryMap]'
        continue
    if not in_map or not line or line.startswith('#'):
        continue
    fields = [part.strip() for part in line.split(',')]
    declared[int(fields[0], 16)] = (fields[2].strip('"'), int(fields[1], 16), tuple(fields[3:]))
assert declared, 'no firmware regions parsed'

# No two regions overlap, so no address is described twice.
ordered = sorted(regions, key=lambda region: region[1])
for previous, current in zip(ordered, ordered[1:], strict=False):
    if previous[1] + previous[2] > current[1]:
        raise SystemExit(f'{previous[0]} and {current[0]} overlap at {current[1]:#x}')

# Every region the firmware declares in DDR is described by the UEFI table.
for base, (name, size, _) in sorted(declared.items()):
    if not [region for region in regions if region[1] <= base < region[1] + region[2]]:
        raise SystemExit(f'firmware region "{name}" at {base:#x} ({size:#x}) is absent from the memory map')

# The CPU vectors page carries the firmware's own type and attributes.
vectors = [region for region in regions if region[1] == 0xA7600000]
if len(vectors) != 1:
    raise SystemExit(f'expected one region at 0xA7600000, found {len(vectors)}')
name, base, size, attributes = vectors[0]
if (name, size) != ('CPU Vectors', 0x1000):
    raise SystemExit(f'0xA7600000: {name} of {size:#x} bytes, expected CPU Vectors of 0x1000')
if attributes != declared[0xA7600000][2]:
    raise SystemExit(f'CPU Vectors attributes {attributes} differ from the firmware {declared[0xA7600000][2]}')
print(f'PASS: {len(regions)} regions cover all {len(declared)} firmware regions, CPU Vectors at 0xA7600000')
