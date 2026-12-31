#!/usr/bin/env python3
"""Build the arm64e libfirehose_kernel.a consumed by the kernel link.

Compile libdispatch's firehose_buffer.c against the pinned XNU export headers
and the pinned libdispatch tree, then archive the single object. Every input
hash is checked against scripts/firehose_inputs.sha256 before compiling.
"""
import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from target import SDK, XNU_16K_DIR

MANIFEST = Path(__file__).resolve().parent / 'firehose_inputs.sha256'
LIBDISPATCH_PIN = '701f4d1a24ae9c6863901bbbb22624b7d1b87321'
LIBDISPATCH_TARBALL_SHA256 = 'ec62694a01efffb87cce7e66ee448a0f005b1a133eacb4237243bb0d25d4f429'
LIBDISPATCH_DIR = f'libdispatch-{LIBDISPATCH_PIN}'
ARCHIVE = 'libfirehose_kernel.a'
MEMBER = 'firehose_buffer.o'
DEFAULT_OUT = SDK / 'tree/.cache/fakeroot/usr/local/lib/kernel' / ARCHIVE
REQUIRED_DEFS = {
    '___firehose_buffer_create', '___firehose_buffer_tracepoint_flush',
    '___firehose_buffer_tracepoint_reserve', '___firehose_kernel_configuration_valid',
    '___firehose_merge_updates', '_firehose_buffer_create',
    '_firehose_buffer_ring_enqueue', '_firehose_buffer_tracepoint_reserve_slow',
}
EXPECTED_IMPORTS = {
    '___firehose_allocate', '___firehose_buffer_kernel_chunk_count',
    '___firehose_buffer_push_to_logd', '___firehose_critical_region_enter',
    '___firehose_critical_region_leave', '___firehose_num_kernel_io_pages',
    '_bzero', '_current_thread', '_mach_continuous_time', '_panic', '_thread_tid',
}


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_manifest(path=MANIFEST):
    entries = []
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        digest, key = line.split('  ', 1)
        entries.append((digest, key))
    return entries


def check_inputs(entries, roots):
    for digest, key in entries:
        prefix, _, rest = key.partition('/')
        if prefix not in roots:
            raise ValueError(f'unknown manifest prefix: {key}')
        path = roots[prefix] / rest
        if not path.is_file():
            raise ValueError(f'missing pinned input: {path}')
        actual = sha256(path)
        if actual != digest:
            raise ValueError(f'hash mismatch: {path}: expected {digest}, got {actual}')
    return len(entries)


def extract_libdispatch(source, work):
    source = Path(source)
    if source.is_dir():
        target = Path(work) / LIBDISPATCH_DIR
        target.symlink_to(source.resolve())
        return LIBDISPATCH_DIR
    actual = sha256(source)
    if actual != LIBDISPATCH_TARBALL_SHA256:
        raise ValueError(f'{source}: expected sha256 {LIBDISPATCH_TARBALL_SHA256}, got {actual}')
    with tarfile.open(source) as archive:
        archive.extractall(work, filter='data')
    if not (Path(work) / LIBDISPATCH_DIR).is_dir():
        raise ValueError(f'{source}: missing {LIBDISPATCH_DIR}')
    return LIBDISPATCH_DIR


def compile_command(source, export_headers, sdk, libdispatch):
    source = Path(source).resolve()
    export_headers = Path(export_headers).resolve()
    return [
        'xcrun', '--sdk', 'iphoneos', 'clang',
        '-target', 'arm64e-apple-ios27.2', '-isysroot', sdk,
        '-std=gnu11', '-Os', '-g', '-fdebug-compilation-dir=.',
        f'-ffile-prefix-map={source}=xnu/src',
        f'-ffile-prefix-map={export_headers}=xnu/obj/EXPORT_HDRS',
        '-mkernel', '-nostdinc', '-Wno-packed', '-DKERNEL=1', '-DDISPATCH_USE_DTRACE=0',
        '-DOS_ATOMIC_CONFIG_MEMORY_ORDER_DEPENDENCY=1',
        '-DOS_ATOMIC_CONFIG_STARVATION_FREE_ONLY=0',
        f'-I{libdispatch}', f'-I{export_headers}/osfmk', f'-I{export_headers}/bsd',
        f'-I{export_headers}/libkern', f'-I{export_headers}/pexpert',
        f'-I{source}/EXTERNAL_HEADERS',
        f'-I{export_headers}/libkern/os', f'-I{export_headers}/libkern/firehose',
        f'-I{sdk}/usr/include', '-MD', '-MF', 'deps.d', '-c',
        f'{libdispatch}/src/firehose/firehose_buffer.c', '-o', MEMBER,
    ]


def nm_names(archive, flag):
    output = subprocess.check_output(['xcrun', 'nm', flag, str(archive)], text=True)
    return {line for line in output.splitlines() if line.startswith('_')}


def check_archive(archive):
    archs = subprocess.check_output(['xcrun', 'lipo', '-archs', str(archive)], text=True).strip()
    if archs != 'arm64e':
        raise ValueError(f'{archive}: expected arm64e, got {archs}')
    members = [line.strip() for line in subprocess.check_output(
        ['xcrun', 'ar', '-t', str(archive)], text=True).splitlines() if line.strip()]
    if members != ['__.SYMDEF SORTED', MEMBER]:
        raise ValueError(f'{archive}: unexpected archive members: {members}')
    defs = nm_names(archive, '-gUj')
    if defs != REQUIRED_DEFS:
        raise ValueError(f'{archive}: unexpected definitions: {sorted(defs ^ REQUIRED_DEFS)}')
    imports = nm_names(archive, '-guj') - defs
    if imports != EXPECTED_IMPORTS:
        raise ValueError(f'{archive}: unexpected imports: {sorted(imports ^ EXPECTED_IMPORTS)}')


def build(source, export_headers, libdispatch, out, manifest=MANIFEST):
    source = Path(source)
    export_headers = Path(export_headers)
    out = Path(out)
    sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
    entries = read_manifest(manifest)
    out.parent.mkdir(parents=True, exist_ok=True)
    old_umask = os.umask(0o022)
    try:
        with tempfile.TemporaryDirectory(prefix='.firehose-', dir=out.parent) as work:
            work = Path(work)
            rel_d = extract_libdispatch(libdispatch, work)
            check_inputs(entries, {
                'sdk': Path(sdk),
                'export': export_headers,
                'source': source,
                'libdispatch': work / rel_d,
            })
            env = {k: v for k, v in os.environ.items()
                   if k not in ('CPATH', 'C_INCLUDE_PATH', 'SDKROOT')}
            env.update(TMPDIR=str(work), ZERO_AR_DATE='1')
            subprocess.run(compile_command(source, export_headers, sdk, rel_d),
                           cwd=work, env=env, check=True)
            listing = subprocess.check_output(['xcrun', 'otool', '-l', MEMBER],
                                              cwd=work, text=True)
            if 'LC_CODE_SIGNATURE' in listing:
                raise ValueError(f'{MEMBER}: unexpected LC_CODE_SIGNATURE')
            subprocess.run(['xcrun', 'libtool', '-static', '-o', ARCHIVE, MEMBER],
                           cwd=work, env=env, check=True)
            archive = work / ARCHIVE
            check_archive(archive)
            obj_sha = sha256(work / MEMBER)
            archive_sha = sha256(archive)
            shutil.move(str(archive), str(out))
    finally:
        os.umask(old_umask)
    print(MEMBER, obj_sha)
    print('archive', archive_sha)
    return archive_sha


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('libdispatch', type=Path,
                        help='Pinned dispatch.tar.gz or extracted libdispatch tree')
    parser.add_argument('--xnu-source', type=Path, default=XNU_16K_DIR / 'source',
                        help='XNU source root containing EXTERNAL_HEADERS')
    parser.add_argument('--export-headers', type=Path,
                        default=XNU_16K_DIR / 'obj/EXPORT_HDRS',
                        help='Generated EXPORT_HDRS directory')
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    try:
        build(args.xnu_source, args.export_headers, args.libdispatch, args.out)
    except (OSError, ValueError, subprocess.CalledProcessError, tarfile.TarError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
