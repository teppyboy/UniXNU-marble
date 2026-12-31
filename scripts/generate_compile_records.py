#!/usr/bin/env python3
"""Emit native kernel compile records for the boot, storage and GPU units.

Each record comes from a real clang -MJ invocation against a real XNU board
record template.  Unit lists and compiler flags come from the build scripts:
``build_board.board_sources``, ``build_device.stage_kernel_inputs``,
``build_device.storage_units`` and ``build_device.kernel_gpu_sources``.
``scripts/compile_recipes.json`` only lists per-unit template, extra flag and
late overrides.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_board as board
import build_device as build
import kernel_toolchain as k
from target import DEVICE, KERNEL, SDK

RECIPES = Path(__file__).with_name('compile_recipes.json')
C_DROP = {'--driver-mode=g++', '-fsized-deallocation', '-fapple-kext',
          '-fc++-static-destructors=none'}
STORAGE_INCLUDES = ('package/MarblePkg/Include', 'package',
                    'shared/sources/RamBlock', 'shared/sources/ShengUfs')
GPU_INCLUDES = ('package', 'package/MarblePkg/Include', 'package/audio',
                'shared/sources/Adreno740', 'shared/sources/AdrenoPM4',
                'shared/sources/AdrenoFirmware', 'shared/sources/ArmSmmu4K',
                'shared/sources/AdrenoMetal')
STORAGE_TARBALL_SHA256 = 'ec28dca0231ef58c7d347153cf572c60440bf25e198095af02a19bf0167b8438'
PROVIDER_MACRO = 'OSDefineMetaClassAndAbstractStructors(IOBlockStorageDevice,IOService)'
PROVIDER_REPLACEMENT = '''
extern "C" const OSMetaClass *native_source_storage_parent(void);
OSDefineMetaClassWithInit(IOBlockStorageDevice, IOService, )
IOBlockStorageDevice::MetaClass::MetaClass()
    : OSMetaClass("UniXNUBlockStorageDevice", native_source_storage_parent(), sizeof(IOBlockStorageDevice)) {}
OSDefineAbstractStructors(IOBlockStorageDevice, IOService)
OSDefineOperatorMethods(IOBlockStorageDevice)
'''


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def load_recipes(path=RECIPES):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise ValueError(f'Invalid compile recipe: {path}') from exc


def _template_args(recipe_path):
    raw = k.record_json(Path(recipe_path))
    args = list(raw['arguments'])
    clean = []
    index = 0
    while index < len(args):
        flag = args[index]
        if flag in ('-MJ', '-MF'):
            index += 2
            continue
        if flag in ('-idirafter', '-I', '-include') and index + 1 < len(args):
            value = args[index + 1]
            if flag == '-idirafter' and value and not Path(value).exists() \
                    and 'iPhoneOS.platform' not in value:
                index += 2
                continue
            clean += [flag, value]
            index += 2
            continue
        if flag == '-flto=full':
            index += 1
            continue
        clean.append(flag)
        index += 1
    return raw, clean


def emit(jobs, output):
    """Compile jobs with real clang and keep each -MJ record."""
    output = Path(output)
    entries = {}
    for job in jobs:
        stem = job['stem']
        group = job.get('group', 'marble-boot')
        source = Path(job['source'])
        folder = output / group / 'obj'
        folder.mkdir(parents=True, exist_ok=True)
        obj = folder / (stem + '.o')
        record = folder / (stem + '.command.json')
        obj.unlink(missing_ok=True)
        record.unlink(missing_ok=True)
        raw, args = _template_args(job['recipe'])
        if not (raw.get('file') and args.count(raw['file']) == 1 and '-o' in args):
            raise ValueError(f'Invalid template record: {job["recipe"]}')
        old_output = raw.get('output') or raw['arguments'][raw['arguments'].index('-o') + 1]
        args = [str(source) if value == raw['file'] else str(obj) if value == old_output
                else value for value in args]
        if job.get('language') == 'c' and source.suffix == '.c':
            args = [{'-xc++': '-xc', '-std=gnu++2b': '-std=gnu11'}.get(value, value)
                    for value in args if value not in C_DROP]
        args += [str(value) for value in job.get('flags', ())]
        args += ['-MJ', str(record)]
        log = folder / (stem + '.log')
        with log.open('w') as stream:
            result = subprocess.run(args, cwd=raw['directory'], stdout=stream,
                                    stderr=stream, check=False)
        if result.returncode:
            raise RuntimeError(f'{stem} compile failed ({result.returncode}): '
                               f'{log.read_text()[-800:]}')
        emitted = k.read_record(record)
        if emitted['file'] != str(source) or emitted['output'] != str(obj) or not obj.is_file():
            raise ValueError(f'Unexpected emitted record: {record}')
        entries[stem] = {
            'group': group,
            'language': job.get('language', 'c++'),
            'source': str(source),
            'record': record.name,
            'object': obj.name,
            'late': bool(job.get('late', False)),
        }
    return entries


def _recipe_entry(data, stem, derived_late):
    entry = data['units'].get(stem, {})
    if 'late' in entry and bool(entry['late']) != derived_late:
        raise ValueError(f'{stem}: recipe late differs from build_board.unit_late')
    return entry


def boot_jobs(data, tree, cellular, units, bluetooth=False):
    templates = {name: Path(tree) / relative for name, relative in data['templates'].items()}
    major = KERNEL['ipsw']['version'].split('.')[0]
    jobs = []
    for _, source in units:
        stem = source.stem
        late = board.unit_late(source)
        entry = _recipe_entry(data, stem, late)
        flags = (board.unit_flags(source, cellular, bluetooth)
                 + [f'-DMARBLE_IOS{major}=1'] + list(entry.get('flags', ())))
        jobs.append({'stem': stem, 'recipe': templates[entry.get('template', 'iokit')],
                     'source': source, 'flags': flags, 'group': 'marble-boot',
                     'language': 'c' if source.suffix == '.c' else 'c++', 'late': late})
    return jobs


def storage_gpu_units(root=None, storage=None, work=None):
    """Every storage and GPU unit the normal kernel build compiles."""
    root = Path(root or DEVICE)
    storage = Path(storage or SDK / 'marble-storage')
    work = Path(work or board.OUT)
    result = []
    for _, source in build.storage_units(root, storage):
        result.append((source.stem, source, 'c++', 'storage'))
    for source in build.kernel_gpu_sources(work, root):
        result.append((source.stem, source, 'c++' if source.suffix == '.cpp' else 'c', 'gpu'))
    return result


def storage_gpu_jobs(data, tree, root=DEVICE, storage=None, work=None, selected=()):
    tree, root = Path(tree), Path(root)
    storage = Path(storage or SDK / 'marble-storage')
    work = Path(work or board.OUT)
    templates = data['templates']
    osfmk = tree / '.cache/xnu-work/osfmk'
    jobs = []
    for stem, source, language, group in storage_gpu_units(root, storage, work):
        if selected and stem not in selected:
            continue
        if stem == 'NativeAdrenoAccelerator':
            k.stage_accelerator(source)
        if not source.is_file():
            raise FileNotFoundError(f'Missing {group} source: {source}')
        folders = [root / path for path in (STORAGE_INCLUDES if group == 'storage'
                                            else GPU_INCLUDES)]
        if group == 'storage':
            if not osfmk.is_dir():
                raise FileNotFoundError(f'Missing XNU osfmk sources: {osfmk}')
            folders.insert(0, storage / 'include')
        flags = []
        for folder in [*folders, source.parent]:
            flags += ['-I', str(folder)]
        if group == 'storage':
            flags += ['-idirafter', str(osfmk)]
        jobs.append({'stem': stem, 'recipe': tree / templates['c' if language == 'c' else 'iokit'],
                     'source': source, 'flags': flags,
                     'group': 'marble-storage' if group == 'storage' else 'marble-gpu',
                     'language': language, 'late': board.unit_late(source)})
    return jobs


def prepare_storage(tarball, out, sdk=None):
    """Unpack the pinned IOStorageFamily tarball into the storage inputs."""
    tarball, out = Path(tarball), Path(out)
    if sha256(tarball) != STORAGE_TARBALL_SHA256:
        raise ValueError(f'Unexpected IOStorageFamily tarball: {tarball}')
    source = out / 'source'
    with tarfile.open(tarball) as archive:
        archive.extractall(source, filter='data')
    roots = [p for p in source.iterdir() if p.is_dir()]
    if len(roots) != 1:
        raise ValueError(f'Expected one IOStorageFamily root in {tarball}')
    root = roots[0]
    headers = sorted(root.glob('*.h'))
    if len(headers) != 19:
        raise ValueError(f'Expected 19 public IOStorageFamily headers, got {len(headers)}')
    sdk = Path(sdk or subprocess.check_output(
        ['xcrun', '--sdk', 'macosx', '--show-sdk-path'], text=True).strip())
    include = out / 'include/IOKit/storage'
    include.mkdir(parents=True, exist_ok=True)
    for path in headers:
        shutil.copyfile(path, include / path.name)
    shutil.copyfile(sdk / 'usr/include/TargetConditionals.h', out / 'include/TargetConditionals.h')
    original = (root / 'IOBlockStorageDevice.cpp').read_text()
    if original.count(PROVIDER_MACRO) != 1:
        raise ValueError('Pinned IOBlockStorageDevice registration macro changed')
    generated = out / 'generated/IOBlockStorageDevice.cpp'
    generated.parent.mkdir(parents=True, exist_ok=True)
    generated.write_text(original.replace(PROVIDER_MACRO, PROVIDER_REPLACEMENT))
    return {'headers': [p.name for p in headers], 'include': out / 'include',
            'generated': generated, 'source': root}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=DEVICE, help='checkout the build compiles')
    parser.add_argument('--tree', type=Path, default=k.TREE,
                        help='XNU build tree holding the template records')
    parser.add_argument('--output', type=Path, default=SDK, help='records root')
    parser.add_argument('--recipes', type=Path, default=RECIPES)
    parser.add_argument('--storage', type=Path, default=SDK / 'marble-storage',
                        help='storage inputs: include/, generated/, obj/')
    parser.add_argument('--work', type=Path, default=board.OUT,
                        help='kernel work dir the shared staging writes to')
    parser.add_argument('--tarball', type=Path, help='pinned IOStorageFamily tarball')
    parser.add_argument('--prepare-storage', action='store_true',
                        help='regenerate the storage headers and provider source first')
    parser.add_argument('--bluetooth', action='store_true', help='include Bluetooth units')
    parser.add_argument('--groups', nargs='*', default=('boot', 'storage', 'gpu'),
                        help='which unit groups to emit')
    parser.add_argument('--units', nargs='*', default=(), help='only these unit stems')
    args = parser.parse_args()
    data = load_recipes(args.recipes)
    selected = set(args.units)
    if args.prepare_storage:
        if not args.tarball:
            parser.error('--prepare-storage needs --tarball')
        report = prepare_storage(args.tarball, args.storage)
        print(json.dumps({key: str(value) for key, value in report.items()
                          if key != 'headers'}, indent=2))
    entries = {}
    if 'storage' in args.groups or 'gpu' in args.groups:
        args.work.mkdir(parents=True, exist_ok=True)
        jobs = storage_gpu_jobs(data, args.tree, args.root, args.storage, args.work, selected)
        entries.update(emit(jobs, args.output))
    if 'boot' in args.groups:
        extra, cellular, _, _ = build.stage_kernel_inputs(
            args.work, voice_dir=os.environ.get('MARBLE_VOICE_DIR'),
            bluetooth=args.bluetooth)
        units = list(board.board_sources()) + extra
        derived = {source.stem for _, source in units}
        unknown = set(data['units']) - derived
        if unknown:
            raise ValueError(f'Recipe units not produced by the build: {sorted(unknown)}')
        jobs = boot_jobs(data, args.tree, cellular, units, args.bluetooth)
        if selected:
            jobs = [job for job in jobs if job['stem'] in selected]
        entries.update(emit(jobs, args.output))
    manifest = args.output / 'manifest.json'
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(entries, indent=2, sort_keys=True) + '\n')
    print(json.dumps({'units': len(entries), 'manifest': str(manifest)}, indent=2))


if __name__ == '__main__':
    main()
