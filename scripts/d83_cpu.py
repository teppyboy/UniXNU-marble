"""TeaBook D83 object probe. No SDK installation, archive or link."""
import argparse
import hashlib
import importlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CPU_SHA = 'f54bc6e2e0bb7c4a905f2fe7dbeafce849dc5aa3da05adce013449ef6b7aa131'
REQUIRED_SYSTEM_FILES = (
    'System/Library/CoreServices/SystemVersion.plist',
    'System/Library/xpc/launchd.plist',
)
REQUIRED_SYSTEM_DIRS = (
    'System/Library/Posters/DownloadablePosterAppMetadata',
    'private/var/staged_system_apps',
)
RECIPES = {
    '.cpp': ('cpu-proof/pinned/IOPlatformExpert.cpo.json', '4db9f52b12aa6d1efa9beff6e27c7eb749906a26c80302b15fb451e39b362a9a'),
    '.c': ('boot-archive/IOStringFuncs.o.json', 'f8c63b4a09c965d4885b5075b4374a6e3eb7504089521fc447466507f401ba4f'),
    'bsd': ('boot-archive/vfs_subr.o.json', '63bce33aae5c75258196d7f351a0e465444243e836de315fe2599d60de002e00'),
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pinned(path, expected):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f'Input changed: {path}')
    try:
        return json.loads(data.strip().removesuffix(b','))
    except ValueError as exc:
        raise ValueError(f'Invalid JSON: {path}') from exc


def gate(first, second):
    errors = []
    for run in (first, second):
        if run['cpu'] != CPU_SHA or run['objects'].get('MarbleCpu.o') != CPU_SHA:
            errors.append('Raw CPU SHA mismatch')
        errors.extend(run['failed'])
    if first != second:
        errors.append('Independent outputs differ')
    return sorted(set(errors))


def resolve_system_root(build):
    """Use MARBLE_SYSTEM_ROOT when explicitly set, otherwise inputs/system/os."""
    override = os.environ.get('MARBLE_SYSTEM_ROOT')
    if override:
        return Path(override).expanduser()
    return build.parent / 'inputs/system/os'


def validate_system_root(system, expected_build='24C101', expected_version=None):
    """Validate an extracted or mounted 24C101 system root without requiring is_mount()."""
    root = Path(system)
    if not root.is_dir():
        raise ValueError(f'Missing {expected_build} system directory: {root}')
    version = root / 'System/Library/CoreServices/SystemVersion.plist'
    if not version.is_file():
        raise ValueError(f'Missing SystemVersion.plist under {root}')
    try:
        info = plistlib.loads(version.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError, TypeError) as exc:
        raise ValueError(f'Invalid SystemVersion.plist: {version}') from exc
    if not isinstance(info, dict) or info.get('ProductBuildVersion') != expected_build:
        actual = info.get('ProductBuildVersion') if isinstance(info, dict) else None
        raise ValueError(f'Expected {expected_build} system, got {actual!r}: {version}')
    if expected_version is not None and info.get('ProductVersion') != expected_version:
        raise ValueError(
            f'Expected iOS {expected_version} ({expected_build}), '
            f'got {info.get("ProductVersion")!r}: {version}'
        )
    for rel in REQUIRED_SYSTEM_FILES:
        if not (root / rel).is_file():
            raise ValueError(f'Missing required {expected_build} system file: {root / rel}')
    for rel in REQUIRED_SYSTEM_DIRS:
        if not (root / rel).is_dir():
            raise ValueError(f'Missing required {expected_build} system directory: {root / rel}')
    return root.resolve(strict=True)


def compile_pass(root, build, output):
    sys.path.insert(0, str(root/'scripts'))
    board = importlib.import_module('build_board')
    import build_device as device
    import marble_bluetooth as bt
    from target import KERNEL, SYSTEM

    ipsw = KERNEL['ipsw']
    if (root != board.DEVICE or output/'build/kernel' != board.OUT or
            (ipsw['product'], ipsw['device_class'], ipsw['build'], SYSTEM['build']) !=
            ('iPhone16,1', 'd83ap', '24B119', '24C101')):
        raise ValueError('Unexpected checkout, output or profile')
    device.system = validate_system_root(
        resolve_system_root(build),
        expected_build=SYSTEM['build'],
        expected_version=SYSTEM['version'],
    )
    board.OUT.mkdir(parents=True)
    board.generate(board.OUT)
    device.poster_provider_table()
    proof = build/'cpu-proof'
    tree = proof/'tree'
    reference = pinned(proof/'pinned/reference.json', 'ce6410480d2fd778deb4263e75207e9698f6808bbefef8aa80552e2b97757ec0')
    original = Path(reference['directory'])
    anchor = original.parents[4]
    private = output/original.relative_to(anchor)
    (private/'DriverKit').mkdir(parents=True)
    for header in (tree/original.relative_to(anchor)).glob('*.h'):
        shutil.copyfile(header, private/header.name)
    for name in ('IOMemoryDescriptor.h', 'IOMemoryMap.h'):
        shutil.copyfile(tree/'build/obj/EXPORT_HDRS/iokit/DriverKit'/name, private/'DriverKit'/name)
    cpu = output/'MarbleCpu.o'
    direct = [a.replace(str(anchor), str(tree)) for a in reference['arguments']]
    direct[direct.index(reference['file'])] = str(board.PKG/'MarbleCpu.cpp')
    direct[direct.index('-o')+1] = str(cpu)
    # Restore the recorded DWARF paths at compile time, never edit object bytes.
    maps = [f'-fdebug-prefix-map={tree}={anchor}',
            f'-fdebug-prefix-map={board.PKG}={Path(reference["file"]).parent}',
            f'-fdebug-prefix-map={private}={original}']
    subprocess.run(direct + maps, cwd=private, check=True)
    records = {}
    for key, (name, sha) in RECIPES.items():
        recipe = pinned(build/name, sha)
        old = str(Path(recipe['directory']).parents[4])
        cwd = Path(recipe['directory'].replace(old, str(tree)))
        args = [arg.replace(old, str(tree)) for arg in recipe['arguments']]
        stem = Path(recipe['file']).stem
        record = output/(stem+'.mj.json')
        args[args.index('-o')+1] = str(output/(stem+'.o'))
        args += ['-I', str(tree/'src/xnu/osfmk')]
        args += ['-I', str(tree/'src/xnu/bsd'), '-MJ', str(record)]
        subprocess.run(args, cwd=cwd, check=True)
        board.k.read_record(record)
        records[key] = record

    inventory = pinned(build/'boot-archive/candidates.json', '38ab654097215d562fa134d5dae8aadda87e95223f00ab957a950a55ca108ad1')
    sources = [s for _, s in board.board_sources()]
    sources.extend(s for _, s in bt.kernel_units(board.BOOT))
    sources.extend(root/files[0] for files in inventory['preserved']['ABI'].values() if files)
    sources.extend(board.PKG/name for name in ('MarbleCpu.cpp', 'MarbleMetal.c', 'MarbleDisplay.cpp'))
    if len({s.stem.casefold() for s in sources}) != len(sources):
        raise ValueError('Duplicate output')
    result = {'cpu': digest(cpu), 'objects': {}, 'inputs': {}, 'failed': []}
    for source in sources:
        key = 'bsd' if source.stem in ('MarbleSystemOS', 'MarbleMetal', 'MarbleExecutableDirectory27') else source.suffix
        record = records[key]
        cwd = Path(board.k.read_record(record)['directory'])
        try:
            if source.stem == 'MarbleCpu':
                cwd = private
                obj = board.OUT/cpu.name
                command = direct.copy()
                command[command.index('-o')+1] = str(obj)
                qcom = proof/'pinned/qcom'
                includes = [*board.INCLUDES, board.OUT, board.PKG, board.PKG/'audio',
                            qcom/'baseband', qcom/'ipa', source.parent]
                command += ['-I'+str(folder) for folder in includes]
                command += ['-MD', '-MF', str(obj.with_suffix('.d')), *maps]
                (output/'cpu-command.json').write_text(json.dumps(command))
                subprocess.run(command, cwd=cwd, check=True)
            else:
                obj = board.compile_unit((record, source), (proof/'pinned/qcom', None), bluetooth=True)
        except (subprocess.CalledProcessError, RuntimeError) as exc:
            print(source, exc)
            result['failed'].append(source.name)
            continue
        meta = subprocess.check_output(['xcrun', 'vtool', '-show-build', obj], text=True)
        if 'platform IOS' not in meta or 'minos 27.2' not in meta or 'arm64e' not in subprocess.check_output(['file', obj], text=True):
            raise ValueError(f'Unexpected target: {obj}')
        base = board.OUT/source.stem
        deps = board.k.depfile_paths(base.with_suffix('.d'), base.with_suffix('.o'), cwd)
        if source not in deps:
            raise ValueError(f'Missing source dependency: {source}')
        for path in deps:
            if path.resolve().is_relative_to(anchor.parents[1]):
                raise ValueError(f'Historical dependency: {path}')
            label = str(path.relative_to(output)) if path.is_relative_to(output) else str(path)
            if label not in result['inputs']:
                result['inputs'][label] = digest(path)
        result['objects'][obj.name] = digest(obj)
    (output/'result.json').write_text(json.dumps(result, indent=2, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--pass-dir', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o077)
    root = args.root.resolve(strict=True)
    build = root/'outputs/UniXNU_marble/build'
    parent = build/'d83-native/cpu'
    if parent.resolve() != parent:
        raise ValueError('Redirected output directory')
    parent.mkdir(parents=True, exist_ok=True)
    if args.pass_dir:
        out = args.pass_dir.resolve(strict=True)
        if out != parent/'fresh' or any(out.iterdir()):
            raise ValueError('Expected fresh private pass directory')
        os.environ.pop('MARBLE_RECORDS', None)
        os.environ.update(MARBLE_OUTPUT=str(out), TMPDIR=str(out), CLANG_MODULE_CACHE_PATH=str(out/'modules'))
        compile_pass(root, build, out)
        return
    run = Path(tempfile.mkdtemp(dir=parent))
    print(run, flush=True)
    results = []
    for name in ('one', 'two'):
        # Clang embeds the generated poster header path in DWARF. Reuse the
        # pathname, not the files: move the entire pass away before rebuilding.
        out = parent/'fresh'
        out.mkdir()  # Exclusive: never reuse a concurrent or interrupted build.
        try:
            with (run/(name+'.log')).open('w') as log:
                subprocess.run([sys.executable, '-B', __file__, '--root', root, '--pass-dir', out],
                               stdout=log, stderr=subprocess.STDOUT, check=True)
        finally:
            out.rename(run/name)
        try:
            result = json.loads((run/name/'result.json').read_text())
        except (OSError, ValueError) as exc:
            raise RuntimeError(f'Invalid replay result: {run/name}') from exc
        print(name, len(result['objects']), result['cpu'], flush=True)
        results.append(result)
    errors = gate(*results)
    if errors:
        raise SystemExit('; '.join(errors))


if __name__ == '__main__':
    main()
