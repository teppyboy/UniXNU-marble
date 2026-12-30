"""Stage this device repository's sources into generated build directories."""
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from marble_workspace import DEVICE, ROOT, read_json


def copy_source_file(source, destination):
    source, destination = Path(source), Path(destination)
    if (destination.is_file() and not destination.is_symlink()
            and source.stat().st_size == destination.stat().st_size
            and source.read_bytes() == destination.read_bytes()):
        return str(destination)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return str(destination)


def _check_destination_parents(source, destination, entries):
    if destination.is_symlink():
        raise RuntimeError(f'{destination}: staging destination is a symlink')
    for entry in entries:
        relative = entry.relative_to(source)
        for parent in relative.parents:
            path = destination / parent
            if path.is_symlink():
                raise RuntimeError(f'{path}: symlink in staging destination parent of {relative}')
        if entry.is_dir() and not entry.is_symlink() and (destination / relative).is_symlink():
            raise RuntimeError(f'{destination / relative}: staging destination directory is a symlink')


def copy_sources(source, destination, excluded=()):
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve():
        return destination
    if not source.is_dir():
        raise FileNotFoundError(source)
    entries = list(source.rglob('*'))
    _check_destination_parents(source, destination, entries)
    for entry in entries:
        if entry.is_symlink():
            target = destination / entry.relative_to(source)
            if target.is_symlink() or target.is_file():
                target.unlink()
    shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=True,
                    copy_function=copy_source_file,
                    ignore=shutil.ignore_patterns('.git', '__pycache__', *excluded))
    return destination


def _inventory_files(inventory, destination):
    try:
        inventory.lstat()
    except FileNotFoundError:
        return set()
    except OSError as error:
        raise RuntimeError(f'{inventory}: {error}') from error
    if inventory.is_symlink() or not inventory.is_file():
        raise RuntimeError(f'{inventory}: expected a regular file')
    entries = read_json(inventory)
    if not isinstance(entries, list):
        raise RuntimeError(f'{inventory}: expected a list of relative paths')
    for entry in entries:
        if (not isinstance(entry, str) or '\x00' in entry
                or any(part in ('', '.', '..') for part in entry.split('/'))):
            raise RuntimeError(f'{inventory}: invalid relative path {entry!r}')
        # unlink removes a leaf symlink itself, but follows symlinks in its parents.
        if any((destination / parent).is_symlink() for parent in Path(entry).parents):
            raise RuntimeError(f'{inventory}: symlink in parent of {entry!r}')
    return set(entries)


def stage_shared(name, destination):
    source = DEVICE / 'shared/sources' / name
    destination = Path(destination)
    inventory = destination.parent / ('.' + destination.name + '.source-files.json')
    current = {str(path.relative_to(source)) for path in source.rglob('*')
               if path.is_file() or path.is_symlink()}
    if destination.is_symlink():
        raise RuntimeError(f'{inventory}: staging destination is a symlink: {destination}')
    previous = _inventory_files(inventory, destination)
    for relative in previous - current:
        path = destination / relative
        if path.is_symlink() or path.is_file():
            path.unlink()
    result = copy_sources(source, destination)
    inventory.write_text(json.dumps(sorted(current)) + '\n')
    return result


def stage_shared_build(destination):
    return copy_sources(DEVICE / 'shared/source', destination, ('drivers', 'kits'))


def build_source_revision():
    return source_revision('shared-build')


def stage_drivers(destination):
    drivers = {'ArmCpu': 'ArmCpu', 'ArmDTPlatform': 'ArmDTPlatform',
               'DarwinBoot': 'DarwinBoot', 'QcomGeniSpi': 'QcomGeniSpi',
               'ShengUfs': 'NativeUfs', 'Adreno740': 'Adreno740',
               'AdrenoMetal': 'AdrenoMetal', 'GopFramebuffer': 'GopFramebuffer',
               'RamBlock': 'RamBlock', 'SoftwareAES': 'SoftwareAES',
               'AppleKeyStoreState': 'AppleKeyStoreState'}
    for name, target in drivers.items():
        stage_shared(name, destination / 'drivers' / target)


def _reference_pins():
    path = DEVICE / 'profiles/references.json'
    pins = read_json(path)
    if not isinstance(pins, dict) or not pins:
        raise RuntimeError(f'{path}: expected a nonempty reference mapping')
    for name, pin in pins.items():
        if (name in ('', '.', '..') or '/' in name or '\x00' in name
                or not isinstance(pin, list) or len(pin) != 2
                or not all(isinstance(v, str) and v.strip() and '\x00' not in v for v in pin)
                or not re.fullmatch('[0-9a-f]{40}', pin[1])):
            raise RuntimeError(f'{path}: invalid reference {name!r}, expected [url, revision]')
    return pins


def stage_shared_stack(destination):
    pins = _reference_pins()
    destination = stage_shared_build(destination)
    stage_drivers(destination)
    for name in ('ArmSmmu4K', 'AdrenoPM4', 'AdrenoFirmware', 'XnuPrelink'):
        stage_shared(name, destination / 'kits' / name)
    references = destination / 'refer'
    references.mkdir(exist_ok=True)
    for name, (url, revision) in pins.items():
        # prepare() supplies the kernel checkout separately.
        if name == 'xnu':
            continue
        source = DEVICE.parent / 'UniXNU/refer' / name
        if not source.exists():
            source = ROOT / 'references' / name
            if not source.exists():
                source.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=source.parent) as temp:
                    checkout = Path(temp) / name
                    subprocess.run(['git', 'init', '-q', checkout], check=True)
                    subprocess.run(['git', '-C', checkout, 'fetch', '--depth=1', url, revision], check=True)
                    subprocess.run(['git', '-C', checkout, 'checkout', '-q', '--detach', revision], check=True)
                    checkout.rename(source)
        head = subprocess.check_output(['git', '-C', source, 'rev-parse', 'HEAD'], text=True).strip()
        if head != revision:
            raise RuntimeError(f'{source}: expected {revision}, found {head}')
        target = references / name
        if target.is_symlink() and target.resolve() != source.resolve():
            target.unlink()
        if not target.exists():
            target.symlink_to(source.resolve(), target_is_directory=True)
    return destination


def source_revision(name):
    path = DEVICE / 'source_origins.json'
    origins = read_json(path)
    if not isinstance(origins, dict) or not isinstance(origins.get('sources'), list):
        raise RuntimeError(f'{path}: expected a sources list for {name!r}')
    revisions = {}
    for index, row in enumerate(origins['sources']):
        if (not isinstance(row, dict) or not isinstance(row.get('name'), str)
                or not row['name'].strip() or not isinstance(row.get('upstream_commit'), str)
                or not re.fullmatch('[0-9a-f]{40}', row['upstream_commit'])):
            raise RuntimeError(f'{path}: invalid sources[{index}] for {name!r}')
        if row['name'] in revisions:
            raise RuntimeError(f"{path}: duplicate source {row['name']!r}")
        revisions[row['name']] = row['upstream_commit']
    if name not in revisions:
        raise RuntimeError(f'{path}: missing source {name!r}')
    return revisions[name]
