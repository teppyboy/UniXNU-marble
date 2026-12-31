#!/usr/bin/env python3
"""Check GPU allocation, mapping and submission with host IOKit fixtures."""
import argparse
import platform
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'build/marble_gpu_host'
FLAGS = ['-O1', '-g', '-Wall', '-Wextra', '-Werror', '-fsanitize=address,undefined']
CASES = {
    'memory': ['NativeAdrenoMemory'],
    'smmu_memory': ['NativeAdrenoMemory', 'NativeAdrenoSmmuMemory'],
    'vm': ['NativeAdrenoMemory', 'NativeAdrenoSmmuMemory', 'NativeAdrenoVm'],
    'submit': ['NativeAdrenoMemory', 'NativeAdrenoSmmuMemory', 'NativeAdrenoVm',
               'NativeAdrenoRing', 'NativeAdrenoPreempt', 'NativeAdrenoSubmit'],
    'userclient': ['NativeAdrenoMemory', 'NativeAdrenoSmmuMemory', 'NativeAdrenoVm',
                   'NativeAdrenoRing', 'NativeAdrenoPreempt', 'NativeAdrenoSubmit', 'NativeAdrenoUserClient',
                   'NativeAdrenoTimer'],
}
CASES['obs3_manifest'] = CASES['userclient']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('tests', nargs='*', help='Case names; defaults to all cases')
    args = parser.parse_args()
    selected = args.tests or list(CASES)
    unknown = set(selected) - CASES.keys()
    if unknown:
        parser.error('Unknown cases: ' + ', '.join(sorted(unknown)))
    OUT.mkdir(parents=True, exist_ok=True)
    include = OUT / 'include'
    for name in ['IOKit/IOTypes.h', 'IOKit/IOReturn.h', 'IOKit/IOBufferMemoryDescriptor.h',
                 'IOKit/IOLib.h', 'kern/task.h', 'sys/resource_private.h']:
        path = include / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#include "XnuMemoryFixture.h"\n')
    driver = ROOT / 'shared/sources/Adreno740'
    smmu = ROOT / 'shared/sources/ArmSmmu4K'
    def host_source(stem):
        source = driver / (stem + '.cpp')
        if platform.machine() in ('arm64', 'aarch64'):
            return source
        # Use a host fence for ARM barriers in the simulated device only.
        code = source.read_text()
        host = code
        for kind in ('st', 'sy'):
            host = host.replace(f'__asm__ volatile("dsb {kind}":::"memory");',
                                '__atomic_thread_fence(__ATOMIC_SEQ_CST);')
        if host == code:
            return source
        copy = OUT / source.name
        copy.write_text(host)
        return copy

    objects = []
    if any(name != 'memory' for name in selected):
        for stem in ['ArmSmmu4KContext', 'ArmSmmu4KProgram', 'ArmSmmu4KLive', 'ArmSmmu4KStreams']:
            obj = OUT / (stem + '.o')
            subprocess.run(['clang', '-std=c11', *FLAGS, '-c',
                            smmu / (stem + '.c'), '-o', obj], check=True, timeout=90)
            objects.append(obj)
    pm4 = OUT / 'AdrenoPM4.o'
    if any(name in selected for name in ('submit', 'userclient', 'obs3_manifest')):
        subprocess.run(['clang', '-std=c11', *FLAGS, '-c',
                        ROOT / 'shared/sources/AdrenoPM4/AdrenoPM4.c', '-o', pm4], check=True, timeout=90)
    includes = [value for path in [include, driver / 'tests', driver, smmu, ROOT / 'shared/sources/AdrenoPM4']
                for value in ['-I', str(path)]]
    for name in selected:
        binary = OUT / ('test_' + name)
        linked = objects if name != 'memory' else []
        if name in ('submit', 'userclient', 'obs3_manifest'):
            linked = [*linked, pm4]
        test = driver / 'tests' / ('test_' + name + '.cpp')
        if name == 'vm':
            # The last case deliberately retains quarantined buffers. Reclaim host doubles after its assertions.
            code = test.read_text()
            marker = '        CHECK(!fixture.live.empty());\n    }\n    std::printf("PASS:'
            if code.count(marker) != 1:
                raise RuntimeError('VM quarantine fixture changed; review host teardown')
            test = OUT / test.name
            test.write_text(code.replace(marker, '''        CHECK(!fixture.live.empty());
    }
    while (!fixture.live.empty()) fixture.live.back()->release();
    while (!fixture.metadata.empty()) fixtureMetadataFree(fixture.metadata.back());
    std::printf("PASS:'''))
        command = ['clang++', '-std=c++23', *FLAGS, '-Wno-missing-field-initializers',
                   '-Wno-deprecated-volatile', *includes,
                   driver / 'tests/HostKernelHooks.cpp',
                   *[host_source(stem) for stem in CASES[name]],
                   test, *linked, '-o', binary]
        result = subprocess.run(command, capture_output=True, text=True, timeout=90)
        (OUT / (name + '_build.log')).write_text(result.stdout + result.stderr)
        if result.returncode:
            print(result.stdout + result.stderr, end='')
            raise SystemExit(result.returncode)
        result = subprocess.run([binary], capture_output=True, text=True, timeout=60)
        (OUT / (name + '.log')).write_text(result.stdout + result.stderr)
        print(name + ': ' + result.stdout + result.stderr, end='', flush=True)
        if result.returncode:
            raise SystemExit(result.returncode)


if __name__ == '__main__':
    main()
