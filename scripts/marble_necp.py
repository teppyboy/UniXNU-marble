"""Rebuild the XNU core with standalone signing-ID conditions respected."""
import json
import shutil
import subprocess
from pathlib import Path

from kernel_toolchain import archive_members
from target import BUILD, DEVICE, XNU_16K_DIR

LTO_MEMBER = 'justlto.o'


def network_core(archive):
    obj = archive.parent.parent
    src = XNU_16K_DIR / 'source/bsd/net/necp.c'
    patch = DEVICE / 'patches/network/necp-signing-id.patch'
    record = obj / 'bsd/RELEASE/necp.o.json'
    filelist = obj / 'ltolink.filelist'
    nonlto = obj / 'nonlto.o'
    out = BUILD / 'network-core'
    out.mkdir(parents=True, exist_ok=True)
    core = out / archive.name
    inputs = [src, patch, record, filelist, nonlto, archive, __file__]
    if core.exists() and all(Path(f).stat().st_mtime_ns < core.stat().st_mtime_ns for f in inputs):
        return core
    names = archive_members(archive)
    if names.count(LTO_MEMBER) != 1:
        raise ValueError(f'Core archive is not a PRE_LTO build: {archive}')
    source = out / 'necp.c'
    shutil.copyfile(src, source)
    subprocess.run(['patch', '-s', '-F0', str(source), str(patch)], check=True)
    try:
        cmd = json.loads(record.read_text().strip().rstrip(','))
    except (OSError, ValueError) as exc:
        raise ValueError(f'Invalid compile record {record}: {exc}') from exc
    args = cmd['arguments']
    args[args.index(cmd['file'])] = str(source)
    args[args.index('-o') + 1] = str(out / 'necp.o')
    subprocess.run(args + ['-iquote', str(src.parent)], cwd=cmd['directory'], check=True)
    files = filelist.read_text().splitlines()
    files[files.index(str(record.with_suffix('')))] = str(out / 'necp.o')
    (out / 'objects').write_text('\n'.join(files) + '\n')
    lto = out / LTO_MEMBER
    lto.unlink(missing_ok=True)
    # Same stage as MakeInc.kernel PRE_LTO: LTO the bitcode list with nonlto.o
    # and keep the native result in the archive member the final link reads.
    subprocess.run(['xcrun', 'clang++', '-arch', 'arm64e', '-miphoneos-version-min=27.2',
                    '-nostdlib', '-r', str(nonlto), '-Wl,-filelist,' + str(out / 'objects'),
                    '-Wl,-mllvm,-inline-threshold=100',
                    '-Wl,-object_path_lto,' + str(lto), '-o', str(out / 'justlto.tmp.o')],
                   cwd=obj, check=True)
    if not lto.is_file():
        raise RuntimeError(f'LTO stage did not produce {lto}')
    tmp = out / 'core.tmp.a'
    shutil.copyfile(archive, tmp)
    subprocess.run(['xcrun', 'ar', 'rs', str(tmp), str(lto)], check=True)
    if archive_members(tmp) != names:
        raise RuntimeError('Network core archive member set changed')
    tmp.replace(core)
    return core
