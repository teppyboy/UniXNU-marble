#!/usr/bin/env python3
"""Build the board firmware and pack the boot image."""
import gzip
import os
import shutil
import struct
import subprocess
import sys
import tomllib
from pathlib import Path

from prepare_firmware import prepare as prepare_firmware

DEVICE = Path(__file__).resolve().parents[1]
FLAG_LINES = tuple(f'{profile}_CLANGPDB_AARCH64_CC_FLAGS' for profile in ('DEBUG', 'RELEASE', 'NOOPT'))
FIRMWARE_PACKAGES = ('Platforms/Xiaomi', 'Common/Mu', 'Common/Mu_OEM_Sample', 'Mu_Basecore',
                     'Silicon/Qualcomm', 'Silicon/Silicium', 'Silicium-ACPI',
                     'Silicium-ACPI/Platforms/Xiaomi', 'Silicium-ACPI/Silicon/Qualcomm')


def configure_conf(out, tools, roots):
    """Copy the EDK2 Conf templates and pin the source path prefixes."""
    conf = out / 'Conf'
    conf.mkdir(parents=True, exist_ok=True)
    for name in ('target', 'tools_def', 'build_rule'):
        path = conf / (name + '.txt')
        if not path.exists():
            shutil.copyfile(tools / 'Conf' / (name + '.template'), path)
    # Clang bakes the absolute path of ASSERT sites into the binary, so a build
    # tree at a different location would produce different bytes.
    flags = ' '.join(f'-ffile-prefix-map={root}={token}' for root, token in roots)
    path = conf / 'tools_def.txt'
    with path.open(newline='') as stream:
        lines = stream.read().splitlines(keepends=True)
    for index, line in enumerate(lines):
        name, separator, value = line.partition('=')
        if separator and name.strip() in FLAG_LINES:
            kept = ' '.join(t for t in value.split() if not t.startswith('-ffile-prefix-map='))
            ending = '\r\n' if line.endswith('\r\n') else '\n'
            lines[index] = f'{name}= {kept} {flags}{ending}'
    with path.open('w', newline='') as stream:
        stream.write(''.join(lines))
    return conf


def source_roots(out, platform, stack=None):
    roots = [(platform / 'Mu-Silicium', 'Mu-Silicium'), (out, 'build'), (DEVICE, 'marble')]
    if stack is not None:
        roots.append((stack, 'firmware-stack'))
    return sorted(roots, key=lambda root: len(str(root[0])), reverse=True)


def build_environment(workspace, out, platform, packages):
    tools = platform / 'Mu-Silicium/Mu_Basecore/BaseTools'
    return dict(os.environ, WORKSPACE=str(workspace), EDK_TOOLS_PATH=str(tools),
                CONF_PATH=str(out / 'Conf'), PACKAGES_PATH=os.pathsep.join(map(str, packages)),
                PYTHON_COMMAND=sys.executable, CLANG_BIN=str(platform / 'bin') + '/',
                PATH=os.pathsep.join([str(tools / 'BinWrappers/PosixLike'),
                                      str(tools / 'Source/C/bin'), os.environ['PATH']]))


def volume_defines(firmware):
    spec = tomllib.loads((firmware / 'Resources/Configs/marble.toml').read_text())
    base, size = spec['uefi_fd']['base'], spec['uefi_fd']['size']
    if size % 0x1000:
        raise ValueError('Firmware volume size is not a whole number of 4 KiB blocks')
    return ['-D', f'FD_BASE={base:#x}', '-D', f'FD_SIZE={size:#x}', '-D', f'FD_BLOCKS={size // 0x1000:#x}',
            '-D', 'DEVICE_MODEL=0', '-D', 'ENABLE_SECUREBOOT=0']


def build_applications(out, platform, stack):
    if platform.resolve() == (DEVICE / 'firmware').resolve():
        prepare_firmware()
    out.mkdir(parents=True, exist_ok=True)
    firmware = platform / 'Mu-Silicium'
    edk = firmware / 'Mu_Basecore'
    configure_conf(out, edk / 'BaseTools', source_roots(out, platform, stack))
    packages = [edk, DEVICE / 'package', stack / 'package', stack / 'drivers/DarwinBoot',
                firmware, firmware / 'Common/Mu', firmware / 'Silicon/Silicium']
    env = build_environment(out, out, platform, packages)
    with (out / 'build.log').open('w') as log:
        subprocess.run(['build', '-p', 'MarblePkg/MarbleBoot.dsc', '-a', 'AARCH64',
                        '-b', 'RELEASE', '-t', 'CLANGPDB', '-n', os.environ.get('MARBLE_BUILD_JOBS', '1')],
                       cwd=out, env=env, stdout=log, stderr=subprocess.STDOUT, check=True)
    binaries = out / 'Build/MarbleBoot/RELEASE_CLANGPDB/AARCH64'
    return binaries


def build_firmware_volume(out, platform, stack=None):
    """Build marblePkg/marble.dsc into the tree where pack_boot_image reads the FD."""
    out.mkdir(parents=True, exist_ok=True)
    firmware = platform / 'Mu-Silicium'
    configure_conf(out, firmware / 'Mu_Basecore/BaseTools', source_roots(out, platform, stack))
    packages = [firmware / name for name in FIRMWARE_PACKAGES]
    env = build_environment(firmware, out, platform, packages)
    with (out / 'firmware.log').open('w') as log:
        subprocess.run(['build', '-p', 'marblePkg/marble.dsc', '-a', 'AARCH64', '-b', 'RELEASE',
                        '-t', 'CLANGPDB', '-n', os.environ.get('MARBLE_BUILD_JOBS', '1'), *volume_defines(firmware)],
                       cwd=firmware, env=env, stdout=log, stderr=subprocess.STDOUT, check=True)
    return firmware / 'Build/marblePkg/RELEASE_CLANGPDB/FV/SILICIUM_UEFI.fd'


def pack_boot_image(out, platform, payload, name):
    # The reserved panic log starts at 0xb7000000.
    if len(payload) > 0xb7000000 - 0xa8000000:
        raise RuntimeError('Payload reaches the marble panic-log reservation')
    firmware = platform / 'Mu-Silicium'
    spec = tomllib.loads((firmware / 'Resources/Configs/marble.toml').read_text())
    fd = firmware / 'Build/marblePkg/RELEASE_CLANGPDB/FV/SILICIUM_UEFI.fd'
    if fd.stat().st_size != spec['uefi_fd']['size']:
        raise RuntimeError('Firmware size differs from the marble board configuration')
    shim_object, shim = out / 'BootShim.elf', out / 'BootShim.bin'
    shim_source = out / 'BootShim.S'
    shutil.copyfile(firmware / 'BootShim/BootShim.S', shim_source)
    subprocess.run(['patch', '--silent', shim_source,
                    DEVICE / 'patches/BootShim/payload-relocation.patch'], check=True)
    subprocess.run([platform / 'bin/clang', '--target=aarch64-linux-gnu', '-c',
                    shim_source, '-o', shim_object,
                    '-DREQUIRES_KERNEL_HEADER=1', f'-DFD_BASE={spec["uefi_fd"]["base"]:#x}',
                    '-DSHIM_BASE=0xa7000000', f'-DFD_SIZE={fd.stat().st_size:#x}',
                    '-DPAYLOAD_BASE=0xa8000000'], check=True)
    subprocess.run([platform / 'bin/llvm-objcopy', '-O', 'binary', shim_object, shim], check=True)
    raw = bytearray(shim.read_bytes() + fd.read_bytes() + payload)
    struct.pack_into('<Q', raw, 16, (len(raw) + 0x1fffff) & ~0x1fffff)
    kernel = out / 'firmware.bin'
    kernel.write_bytes(gzip.compress(raw, 6) + (platform / 'marble_live.dtb').read_bytes())
    output = out / name
    subprocess.run([sys.executable, firmware / 'Resources/Scripts/mkbootimg.py',
                    '--kernel', kernel, '--ramdisk', firmware / 'Resources/ramdisk',
                    '--header_version', str(spec['boot_image']['header_version']), '-o', output], check=True)
    return output
