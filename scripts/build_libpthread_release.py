#!/usr/bin/env python3
"""Build the RELEASE arm64e libpthread_kernel.a for the 12377 XNU kernel.

Install XNU private
headers (RELEASE, ARM64/BCM2837), compile the three libpthread kern sources
with RELEASE flags (no DEBUG/MACH_ASSERT), compile source_pthread_bootstrap.c
with a generated BSD RELEASE recipe, then archive the four objects.
"""
import argparse
import hashlib
import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / 'shared/source/patches/libpthread/explicit-kernel-address.patch'
SOURCES = ('kern_init', 'kern_support', 'kern_synch')
MEMBERS = (*[s + '.o' for s in SOURCES], 'source_pthread_bootstrap.o')
# XNU defines both names itself; rename the library's copies.
RENAMES = ('current_uthread=pthread_kext_current_uthread', 'pthread_kern=pthread_kext_pthread_kern')
REQUIRED_DEFS = {
    '_pthread_start', '_pthread_stop', '_pthread_internal_functions',
    '_pthread_kext_pthread_kern', '_pthread_kext_current_uthread', '_source_pthread_status',
}
FORBIDDEN_DEFS = {'_pthread_kern', '_current_uthread'}


def installhdrs_command(out, availability_pl, jobs):
    return [
        'make', f'-j{jobs}', 'installhdrs',
        f'XNU_AVAILABILITY_PL={availability_pl}', 'SDKROOT=iphoneos',
        'LARGE_MEMORY_DEFINE=-UARM_LARGE_MEMORY',
        'ARM64_LINK_ADDR=0xfffffff007004000', 'ARM64_PLKSEG_ADDR=0xfffffff004004000',
        'DEPLOYMENT_TARGET_FLAGS=-miphoneos-version-min=27.2 -DXNU_TARGET_OS_IOS',
        'DEPLOYMENT_LINKER_FLAGS=-Wl,-ios_version_min,27.2',
        'BUILD_LTO=0', 'BUILD_WERROR=0',
        f'OBJROOT={out}/obj', f'SYMROOT={out}/sym', f'DSTROOT={out}/dst',
        'ARCH_CONFIGS=ARM64', 'MACHINE_CONFIGS=BCM2837', 'KERNEL_CONFIGS=RELEASE',
        'ARCH_STRING_FOR_CURRENT_MACHINE_CONFIG=arm64e',
        'RC_DARWIN_KERNEL_VERSION=25.5.0', 'RC_ProjectSourceVersion=12377.121.6',
        f'MAKEJOBS=-j{jobs}', 'CFLAGS_EXTRA=-DXNU_ARM64_16K_PAGES=1',
    ]


def compile_command(out, sdk, source, obj):
    framework = (f'{out}/dst/System/Library/Frameworks/Kernel.framework/Versions/A')
    return [
        'xcrun', '--sdk', 'iphoneos', 'clang', '-target', 'arm64e-apple-ios27.2',
        '-isysroot', sdk, '-mkernel', '-ffreestanding', '-fno-builtin', '-fno-stack-check',
        '-std=gnu11', '-fblocks', '-O2', '-mno-implicit-float',
        '-DKERNEL=1', '-DKERNEL_PRIVATE=1', '-DXNU_KERNEL_PRIVATE=1', '-DMACH_KERNEL_PRIVATE=1',
        '-D__PTHREAD_EXPOSE_INTERNALS__=1', '-DABSOLUTETIME_SCALAR_TYPE=1', '-DNEEDS_SCHED_CALL_T=1',
        *(f'-D{rename}' for rename in RENAMES),
        '-Isrc/private', '-Isrc/include', '-Isrc',
        f'-I{framework}/PrivateHeaders', f'-I{framework}/Headers',
        '-Wno-deprecated-declarations', '-MD', '-MF', f'{obj[:-2]}.d', '-c', source, '-o', obj,
    ]


def recipe_defines(recipe):
    args = recipe['arguments']
    return {args[i + 1] for i, value in enumerate(args[:-1]) if value == '-D'}


def check_bootstrap_recipe(recipe):
    defines = recipe_defines(recipe)
    names = {d.split('=', 1)[0] for d in defines}
    if 'RELEASE' not in names or 'DEBUG' in names or 'MACH_ASSERT' in names:
        raise ValueError('Bootstrap recipe is not a RELEASE recipe without DEBUG/MACH_ASSERT')


def bootstrap_command(recipe, source, destination):
    command = []
    arguments = recipe['arguments']
    index = 0
    while index < len(arguments):
        value = arguments[index]
        if value == recipe['file']:
            command.append(str(source))
        elif value == '-o':
            command.extend(['-o', str(destination)])
            index += 1
        else:
            command.append(value)
        index += 1
    return command


def check_symbols(definitions, imports):
    missing = sorted(REQUIRED_DEFS - definitions)
    collisions = sorted(FORBIDDEN_DEFS & definitions)
    if missing:
        raise ValueError(f'Missing libpthread definitions: {missing}')
    if collisions:
        raise ValueError(f'Unrenamed kernel symbols in library: {collisions}')
    if '_pthread_kext_register' not in imports:
        raise ValueError('Library does not register with pthread_kext_register')


def run(command, cwd, log=None, env=None, stdin=None):
    result = subprocess.run(command, cwd=cwd, env=env, stdin=stdin,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if log:
        Path(log).write_text(result.stdout)
    if result.returncode:
        raise SystemExit(f'{command[0]} failed ({result.returncode}): {result.stdout[-4000:]}')
    return result.stdout


def nm_names(path, *flags):
    output = subprocess.check_output(['xcrun', 'nm', '-j', *flags, str(path)], text=True)
    return {line.strip() for line in output.splitlines() if line.startswith('_')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('xnu_tree', type=Path, help='Patched XNU 12377 source tree')
    parser.add_argument('libpthread', type=Path, help='libpthread-539.100.4 source tree')
    parser.add_argument('availability_pl', type=Path, help='AvailabilityVersions availability.pl')
    parser.add_argument('bootstrap_recipe', type=Path, help='Generated bsd/RELEASE/kern_sysctl.o.json')
    parser.add_argument('out', type=Path, help='New output directory')
    parser.add_argument('--jobs', type=int, default=1)
    args = parser.parse_args()
    try:
        recipe = json.loads(args.bootstrap_recipe.read_text().strip().rstrip(','))
        check_bootstrap_recipe(recipe)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(f'{args.bootstrap_recipe}: invalid bootstrap recipe: {error}')
    out = args.out.resolve()
    if out.exists():
        raise SystemExit(f'{out} already exists')
    out.mkdir(parents=True)

    subprocess.run(['cp', '-cR', str(args.xnu_tree), str(out / 'xnu')], check=True)
    env = dict(os.environ, XNU_AVAILABILITY_PL=str(args.availability_pl))
    run(installhdrs_command(out, args.availability_pl, args.jobs), out / 'xnu',
        log=out / 'headers.log', env=env)

    subprocess.run(['cp', '-cR', str(args.libpthread), str(out / 'src')], check=True)
    with PATCH.open('rb') as patch:
        run(['patch', '-p1', '--forward'], out / 'src', log=out / 'patch.log', stdin=patch)

    sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
    for name in SOURCES:
        obj = f'{name}.o'
        run(compile_command(out, sdk, f'src/kern/{name}.c', obj), out, log=out / f'{name}.log')

    run(bootstrap_command(recipe, args.xnu_tree.resolve() / 'bsd/kern/source_pthread_bootstrap.c',
                          out / 'source_pthread_bootstrap.o'),
        recipe['directory'], log=out / 'source_pthread_bootstrap.log')

    archive = out / 'libpthread_kernel.a'
    env = dict(os.environ, ZERO_AR_DATE='1')
    run(['xcrun', 'libtool', '-static', '-o', str(archive), *MEMBERS], out, env=env)
    listing = subprocess.check_output(['xcrun', 'ar', '-t', str(archive)], text=True).splitlines()
    members = [line.strip() for line in listing if line.strip() and not line.startswith('__.SYMDEF')]
    if members != list(MEMBERS):
        raise SystemExit(f'Unexpected archive members: {members}')
    check_symbols(nm_names(archive, '-gU'), nm_names(archive, '-u') - nm_names(archive, '-gU'))
    for name in MEMBERS:
        archs = subprocess.check_output(['xcrun', 'lipo', '-archs', str(out / name)], text=True).strip()
        if archs != 'arm64e':
            raise SystemExit(f'{name}: expected arm64e, got {archs}')
        print(name, hashlib.sha256((out / name).read_bytes()).hexdigest())
    print('archive', hashlib.sha256(archive.read_bytes()).hexdigest())


if __name__ == '__main__':
    main()
