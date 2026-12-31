"""Compile the shared graphics stack against the board kernel SDK."""
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
from functools import cache
from pathlib import Path

from target import BUILD as WORK
from target import (
    DEPLOYMENT_TARGET,
    DEVICE,
    IOS_TARGET,
    KERNEL,
    WORKSPACE,
    XNU_16K_DIR,
)
from target import SDK as ROOT

TREE = ROOT / 'tree'
BUILD = TREE / 'build'
OUT = WORK / 'kernel'
SHARED = DEVICE / 'shared/sources'
NAME = 'mach.release.bcm2837'
BASE = XNU_16K_DIR / 'obj/RELEASE_ARM64_BCM2837'
LINK = BASE / (NAME + '.link')


def unit_record(fallback, stem):
    folder = os.environ.get('MARBLE_RECORDS')
    if folder:
        for suffix in ('.mj.json', '.command.json'):
            path = Path(folder)/(stem + suffix)
            if path.is_file():
                if 'file' not in read_record(path):
                    raise ValueError(f'Expected native record: {path}')
                return path
    return fallback


def stage_accelerator(source):
    text = (SHARED/'Adreno740'/source.name).read_text().replace(
        '../AdrenoMetal/OriginalAcceleratorABI.h', 'OriginalAcceleratorABI.h')
    if not source.is_file() or source.read_text() != text:
        source.write_text(text)


def gpu_record(source):
    # Native validation needs the staged file to exist even on a clean build.
    if source == OUT/'NativeAdrenoAccelerator.cpp':
        stage_accelerator(source)
    record = unit_record(ROOT/'marble-gpu/obj'/(source.stem + '.command.json'), source.stem)
    recipe = read_record(record)
    if 'file' in recipe and (Path(recipe['directory'])/recipe['file']).resolve() != source.resolve():
        raise ValueError(f'Unexpected GPU source in {record}: expected {source}')
    return record


def record_json(path):
    try:
        return json.loads(path.read_text().strip().removesuffix(','))
    except (OSError, ValueError) as exc:
        raise ValueError(f'Invalid compile record: {path}') from exc


def read_record(path):
    r = record_json(path)
    if not isinstance(r, dict):
        raise ValueError('Expected one compile record')
    src = r.setdefault('source', r.get('file'))
    args = r.get('arguments')
    if not (isinstance(src, str) and src and src == r.get('file', src)
            and isinstance(r.get('directory'), str) and Path(r['directory']).is_absolute()
            and isinstance(args, list) and all(isinstance(x, str) and x for x in args)
            and args.count(src) == args.count('-o') == 1 and args[-1] != '-o'):
        raise ValueError('Invalid compile record')
    if 'file' in r:
        if r.get('output') != args[args.index('-o') + 1]:
            raise ValueError('Inconsistent output')
        validate_native(args, src, r['output'], Path(r['directory']))
    elif path.name.endswith('.mj.json'):
        raise ValueError('Missing native file')
    return r


@cache
def native_clang():
    return subprocess.check_output(['xcrun', '--find', 'clang'], text=True).strip()


# Trusted local clang -MJ records only. Consume operands, never pass through
# arbitrary driver/cc1 switches or reinterpret a macro value as a switch.
def validate_native(args, source, output, cwd):
    if (args.count('-o') != 1 or args.count(source) != 1 or args.count('-c') != 1
            or args[0] != native_clang() or not cwd.is_dir() or not (cwd/source).is_file()
            or source.startswith('-') or any(a.startswith('@') or '\0' in a for a in args)):
        raise ValueError('Invalid local clang invocation')
    allowed = {
        '-c', '-std=gnu++2b', '-std=gnu11', '-fsized-deallocation', '-fapple-kext', '-g', '-nostdlibinc',
        '-ferror-limit=10000', '-fno-builtin', '-fno-common', '-ftrivial-auto-var-init=zero',
        '-fsigned-bitfields', '-fmerge-all-constants', '-fc++-static-destructors=none', '-mno-implicit-sme',
        '-momit-leaf-frame-pointer', '-fno-strict-aliasing', '-mkernel', '-O2', '-Oz', '-mlinker-version=1166.2',
        '-flto=full',
    }
    target = '--target=' + IOS_TARGET
    minimum = '-mios-version-min=' + DEPLOYMENT_TARGET
    suffix = Path(source).suffix
    if suffix not in ('.c', '.cpp', '.cc', '.cxx', '.C'):
        raise ValueError('Invalid clang source')
    language = '-xc' if suffix == '.c' else '-xc++'
    if language == '-xc++':
        allowed.add('--driver-mode=g++')
    required = {'-c', '-x', '-mkernel', '-arch', '-o', source, minimum, target, 'KERNEL', 'XNU_ARM64_16K_PAGES'}
    it = iter(args[1:])
    for arg in it:
        if arg.startswith('-x'):
            if arg == '-x' and next(it, '') == 'c':
                arg = '-xc'
            if '-x' not in required or arg != language:
                raise ValueError('Invalid clang language')
            required.remove('-x')
        elif arg in (source, minimum) or arg in allowed:
            required.discard(arg)
        elif arg in (target, target+'.0'):
            required.discard(target)
        elif arg in ('-arch', '-o'):
            if next(it, '') != ('arm64e' if arg == '-arch' else output):
                raise ValueError(arg)
            required.discard(arg)
        elif arg.startswith(('-D', '-U')):
            value = arg[2:] or next(it, '')
            name = value.partition('=')[0]
            if not re.fullmatch(r'[a-zA-Z_]\w*', name):
                raise ValueError(value)
            if name in ('KERNEL', 'XNU_ARM64_16K_PAGES', 'arm64', 'ARM64', '__ARM64__', 'LP64',
                        'PAGE_SIZE_FIXED', 'XNU_TARGET_OS_IOS', 'XNU_PLATFORM_iPhoneOS', 'ARM64_BOARD_CONFIG_BCM2837'):
                if arg.startswith('-U') or value not in (name, name+'=1'):
                    raise ValueError(value)
                required.discard(name)
            elif (name.startswith(('ARM64_BOARD_CONFIG_', 'XNU_TARGET_OS_', 'XNU_PLATFORM_', 'TARGET_OS_',
                                   '__arm', '__aarch', '__ARM', '__ENVIRONMENT_'))
                  or re.fullmatch(r'XNU_ARM64_.*_PAGES', name)
                  or name in ('__LP64__', '_LP64', '__ILP32__', '__x86_64__', '__i386__', '__SIZEOF_POINTER__')):
                raise ValueError(value)
        elif arg.startswith('-I') or arg in ('-idirafter', '-include'):
            path = arg[2:] if arg.startswith('-I') and len(arg) > 2 else next(it, '')
            if not path or path.startswith('-') or (Path(path).is_absolute() and not Path(path).exists()
                    and not path.startswith('/Applications/Xcode.app/Contents/Developer/Platforms/iPhoneOS.platform/Developer/SDKs/')):
                raise ValueError(f'Invalid include: {path}')
        elif arg == '-Xclang':
            cc1 = next(it, '')
            if cc1 not in ('-fno-odr-hash-protocols', '-Wno-error=allocator-wrappers') and not re.fullmatch(
                    r'-clang-vendor-feature=\+[a-zA-Z0-9]+', cc1):
                raise ValueError(cc1)
        elif not re.fullmatch(r'-W(?:no-[\w+-]+|everything|frame-larger-than=0|undef-prefix=\w+|'
                              r'array-bounds-pointer-arithmetic|conditional-uninitialized|'
                              r'xnu-typed-allocators|implicit-int-conversion|pointer-arith|shorten-64-to-32)', arg):
            raise ValueError(f'Unsupported clang option: {arg}')
    if required:
        raise ValueError(f'Missing kernel options: {required}')


def compiler_id(exe, cwd):
    path = (Path(cwd)/(exe if '/' in exe else shutil.which(exe) or exe)).resolve(strict=True)
    stat = path.stat()
    return str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def legacy_roots(directory):
    saved, marker, _ = directory.partition('/tree/build/')
    workspace, outputs, product = saved.partition('/outputs/')
    if (not marker or not outputs or not product or not Path(workspace).is_absolute()
            or '/outputs/' in product or '..' in Path(directory).parts):
        raise ValueError(f'Unsupported SDK anchor: {directory}')
    return Path(saved), Path(workspace)


def relocate(value, roots):
    saved, workspace = roots
    match = re.match(r'(?:-I|-L|-F|[^/]*[,=])?(?=/)', value)
    if not match:
        if '/outputs/' in value or '/tree/build/' in value:
            raise ValueError(f'Unsupported SDK path: {value}')
        return value
    prefix = match[0]
    path = Path(value[len(prefix):])
    if '..' in path.parts:
        raise ValueError(f'Ambiguous SDK path: {value}')
    if path.is_relative_to(saved):
        path = ROOT/path.relative_to(saved)
    elif '/outputs/' in value or '/tree/build/' in value:
        raise ValueError(f'Stale SDK root: {value}')
    elif path.is_relative_to(workspace):
        path = WORKSPACE/path.relative_to(workspace)
    xnu = XNU_16K_DIR/'source'
    for old, new in ((BUILD/'xnu/ios-release-obj', XNU_16K_DIR/'obj'),
                     (BUILD/'xnu/ios-obj', XNU_16K_DIR/'obj'), (ROOT/'xnu', xnu),
                     (TREE/'.cache/xnu-work', xnu), (TREE/'kits/marble', DEVICE/'package'),
                     (TREE/'kits', SHARED), (TREE/'drivers', SHARED)):
        if path.is_relative_to(old):
            return prefix+str(new/path.relative_to(old))
    if path.is_relative_to(ROOT/'xnu-work'):
        parts = path.relative_to(ROOT/'xnu-work').parts
        if not parts:
            raise ValueError(value)
        path = xnu.joinpath(*parts[1:])
    elif path.is_relative_to(DEVICE):
        parts = path.relative_to(DEVICE).parts
        if len(parts) >= 2 and parts[1] == 'sources':
            path = SHARED.joinpath(*parts[2:])
        elif len(parts) >= 2 and parts[0] == 'package' and parts[1].endswith(('-display', '-runtime')):
            path = DEVICE.joinpath('package', parts[1].rsplit('-', 1)[1], *parts[2:])
    return prefix+str(path)


def link_inputs(flags, archives):
    flags, archives = shlex.split(flags)[1:], shlex.split(archives)
    roots = {legacy_roots(part[part.index('/'):]) for token in flags+archives
             for part in token.split(',') if '/tree/build/' in part and '/outputs/' in part}
    if len(roots) != 1:
        raise ValueError('Missing or ambiguous linker SDK anchor')
    anchor = roots.pop()
    def moved(tokens):
        return [','.join(relocate(part, anchor) for part in token.split(',')) for token in tokens]
    return moved(flags), moved(archives)


def depfile_paths(depfile, obj, cwd):
    text = depfile.read_text().replace('\\\n', ' ')
    lhs, sep, rhs = text.strip().partition(':')
    if (not sep or lhs.replace('\\ ', ' ') != str(obj) or '\n' in rhs or ':' in rhs
            or rhs.endswith('\\') or '\0' in rhs):
        return []
    paths = []
    token = []
    it = iter(rhs)
    for ch in it:
        if ch == '\\':
            nxt = next(it, '')
            if nxt in (' ', '\t', '#', '\\'):
                token.append(nxt)
            else:
                token.append(ch)
                if nxt:
                    token.append(nxt)
        elif ch in (' ', '\t', '\r', '\n'):
            if token:
                paths.append(Path(''.join(token)))
                token.clear()
        else:
            token.append(ch)
    if token:
        paths.append(Path(''.join(token)))
    return [Path(cwd)/p for p in paths]


def stamp_value(signature, depfile):
    return signature + ' ' + hashlib.sha256(depfile.read_bytes()).hexdigest()


def needs_compile(source, target, depfile, stamp, signature, obj, cwd):
    try:
        if not target.is_file() or stamp.read_text().strip() != stamp_value(signature, depfile):
            return True
        deps = depfile_paths(depfile, obj, cwd)
        mtime = target.stat().st_mtime_ns
        return (source not in deps or any(not p.is_file() or p.stat().st_mtime_ns > mtime for p in deps))
    except (OSError, UnicodeError):
        return True


def unit_paths(recipe, override):
    if override is not None:
        source = override
    else:
        original = Path(recipe['source'])
        group = original.parent.name
        if 'file' in recipe:
            source = Path(recipe['directory'])/original
        elif original.stem == 'NativeAdrenoAccelerator':
            source = OUT/original.name
        else:
            source = (DEVICE/'package' if group == 'marble' else SHARED/group)/original.name
    return source, OUT/(source.stem + '.o')


def compile_source(record, override=None, extra=(), late_init=False, audio_slots=None, incremental=False):
    recipe = read_record(record)
    original = Path(recipe['source'])
    source, obj = unit_paths(recipe, override)
    if 'file' not in recipe and override is None and original.stem == 'NativeAdrenoAccelerator':
        stage_accelerator(source)
    is_late = late_init or source.stem in ('MarbleBacklight', 'NativeAdrenoAccelerator', 'NativeLegacyDisplay', 'NativeGOPPresenter')
    final_obj = obj.with_suffix('.late.o') if is_late else obj
    depfile = OUT/(source.stem + '.d')
    stamp = OUT/(source.stem + '.flags')
    if 'file' in recipe:
        cwd = recipe['directory']
        flags = recipe['arguments'].copy()
        flags[flags.index(recipe['file'])] = str(source)
    else:
        roots = legacy_roots(recipe['directory'])
        cwd = relocate(recipe['directory'], roots)
        # Historical compile records defined two targets at once.
        major = KERNEL['ipsw']['version'].split('.')[0]
        flags = []
        for arg in recipe['arguments']:
            define = re.fullmatch(r'-DMARBLE_IOS([0-9]+)(?:_GPU)?', arg.partition('=')[0])
            if define and define[1] != major:
                continue
            if arg.startswith('-DXNU_NATIVE_CS_HASH_CACHE='):
                flags.append('-DXNU_NATIVE_CS_HASH_CACHE=0')
                continue
            flags.append(relocate(arg, roots))
        if '-DXNU_ARM64_16K_PAGES=1' not in flags:
            flags.append('-DXNU_ARM64_16K_PAGES=1')
        flags[1:1] = ['-I', str(OUT)]
        flags[flags.index(relocate(str(original), roots))] = str(source)
    flags[flags.index('-o') + 1] = str(obj)
    flags.extend(extra)
    if 'file' in recipe:
        validate_native(flags, str(source), str(obj), Path(cwd))
    if audio_slots is None:
        flags += ['-MD', '-MF', str(depfile)]
    signature = hashlib.sha256(json.dumps([flags, compiler_id(flags[0], cwd), cwd, is_late, audio_slots is not None]).encode()).hexdigest()
    if incremental and audio_slots is None and not needs_compile(source, final_obj, depfile, stamp, signature, obj, cwd):
        return final_obj
    stamp.unlink(missing_ok=True)
    depfile.unlink(missing_ok=True)
    if audio_slots is not None:
        from build_ioaudio import compile_driver
        compile_driver(flags, cwd, audio_slots, obj)
    else:
        with obj.with_suffix('.log').open('w') as log:
            result = subprocess.run(flags, cwd=cwd, stdout=log, stderr=log, check=False)
        if result.returncode:
            raise RuntimeError(obj.with_suffix('.log').read_text()[:1200])
    if is_late:
        subprocess.run(['/opt/homebrew/opt/llvm/bin/llvm-objcopy', '--remove-section=__DATA,__mod_init_func',
                        '--globalize-symbol=__GLOBAL__sub_I_' + source.name, obj, final_obj], check=True)
    if audio_slots is None and depfile.is_file():
        stamp.write_text(stamp_value(signature, depfile) + '\n')
    return final_obj


def archive_members(archive):
    listing = subprocess.check_output(['xcrun', 'ar', 't', str(archive)], text=True)
    return [line.strip() for line in listing.splitlines()
            if line.strip() and not line.strip().startswith('__.SYMDEF')]


def link(families=('marble-gpu', 'marble-boot'), core=None, extra_archives=()):
    def saved(ext):
        return LINK/(NAME + '.' + ext)
    flags, archives = link_inputs((BASE/'.LDFLAGS').read_text().strip('\0\n'), saved('linkarchives').read_text())
    core = Path(core or saved('a'))
    # XNU writes the justlto.o member and the LTO link flags only together
    # when the release tree was built with BUILD_LTO=1.
    pre_lto = 'justlto.o' in archive_members(core)
    lto_flags = [any(key in s for s in flags) for key in ('object_path_lto', '-dead_strip')]
    if pre_lto and not all(lto_flags):
        raise ValueError('PRE_LTO core archive requires the LTO dead_strip link flags')
    if not pre_lto and any(lto_flags):
        raise ValueError('LTO link flags require a PRE_LTO core archive')
    flags = ['-Wl,-object_path_lto,' + str(OUT/'lto.o') if 'object_path_lto' in s else s for s in flags]
    exports = str(ROOT / 'board-release.exports')
    flags = [f'-Wl,-exported_symbols_list,{exports}' if s.startswith('-Wl,-exported_symbols_list,') else s for s in flags]
    if not any(s.startswith('-Wl,-exported_symbols_list,') for s in flags):
        flags.append(f'-Wl,-exported_symbols_list,{exports}')
    mapped = set()
    for i, token in enumerate(archives):
        prefix, sep, path = token.rpartition(',')
        for family in families:
            for base in (BUILD, BUILD.resolve()):
                if Path(path).is_relative_to(base/family):
                    archives[i] = prefix+sep+str(OUT/Path(path).relative_to(base/family))
                    mapped.add(family)
    missing = [family for family in families if family not in mapped]
    if missing:
        raise ValueError('Link archives omit board families: ' + ', '.join(missing))
    for extra in extra_archives:
        path = Path(extra)
        if not path.is_file():
            raise ValueError(f'Link archive absent: {path}')
        archives.append(str(path))
    # Give ld the arm64e.kernel subtype before it opens the archives.
    subprocess.run(['xcrun', '--sdk', 'iphoneos', 'clang', '-arch', 'arm64e', '-mkernel', '-xc',
                    '-c', '/dev/null', '-o', OUT/'abi.o'], check=True)
    # An explicit section keeps the display ABI adapter independent of linker padding.
    swap_space = OUT/'swap_end.reserved'
    swap_space.write_bytes(bytes(256))
    subprocess.run(['xcrun', '--sdk', 'iphoneos', 'clang', *flags, OUT/'abi.o',
                    '-Wl,-sectcreate,__TEXT_EXEC,__swap_end,' + str(swap_space),
                    '-Wl,-sectalign,__TEXT_EXEC,__swap_end,10',
                    '-Wl,-force_load,' + str(core),
                    *archives, '-o', OUT/'kernel.unstripped'], cwd=TREE, check=True)
    subprocess.run(['xcrun', 'strip', '-S', OUT/'kernel.unstripped', '-o', OUT/'kernel.native.macho'], check=True)
