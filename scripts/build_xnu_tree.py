#!/usr/bin/env python3
"""Build the native macOS XNU RELEASE tree the board kernel link expects.

Replaces the Linux-only ``build_xnu_objects.sh``.  It replays the pinned XNU
sources, keeps or rebuilds the BUILD_LTO=1 RELEASE ARM64 BCM2837 objects under
``<output>/inputs/sdk/tree/build/xnu/ios-release-obj``, and runs XNU's own
MakeInc.kernel rules to write the link records the kernel link reads:
``.LDFLAGS``, the PRE_LTO core archive and ``.linkarchives``.

A seed tree (``--seed``, a previous work directory with ``src`` and ``obj``)
supplies the generated headers, SETUP tools and already-compiled objects.  Each
seeded object is reused only when every dependency recorded in its ``.d`` file
is byte-identical to the replay of the current checkout; the rest are rebuilt
through the same make invocation.
"""
import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from target import ROOT  # noqa: E402

BOARD = Path(__file__).resolve().parents[1]
REPLAY = BOARD / 'scripts/replay_marble.py'
UNIXNU_PIN = '58fd80fd6f5561f0a1e7397f4828f250f798989c'
APPLE_PIN = 'ac9718fb1af618d5ce8678d0dc6e8a58f252216f'
TRUSTCACHE_PIN = 'aca3beaa3dfbd42498b42c5e5ce20a938e6554e5'
TRUSTCACHE_TAG = 'xnu-8796.101.5'
FIREHOSE_HEADER_SHA256 = 'b1da2269d930974d1fb122d90446534553829dc2a3b090b3d0ea0813fd95dd45'
FIREHOSE_STAGED_SHA256 = '14be8d31d66882894037431ec5df75a88e39e2100e8246a7df20ac2f708b6cb2'
FIREHOSE_UNIFDEF = ('-DKERNEL=1', '-DOS_FIREHOSE_SPI=1', '-DOS_VOUCHER_ACTIVITY_SPI_TYPES=1',
                    '-UOS_VOUCHER_ACTIVITY_SPI')
COMPONENTS = ('osfmk', 'bsd', 'libkern', 'iokit', 'pexpert', 'libsa', 'security', 'san')
# build_device.kernel_build links these board archive families.
ARCHIVES = {'marble-gpu': 'libMarbleGpu.a', 'marble-boot': 'libMarbleBoot.a',
            'marble-storage': 'libMarbleStorage.a', 'armcpu': 'libArmCpu.a',
            'armdt-platform': 'libArmDTPlatform.a'}
FLAGS = ('-Wno-reserved-identifier -Wno-pre-c11-compat -Wno-missing-designated-field-initializers '
         '-Wno-suggest-override -Wno-unnecessary-virtual-specifier -Wno-suggest-destructor-override '
         '-Wno-ms-bitfield-padding')
DEFCONFIG = BOARD / 'configs/marble_defconfig'
SWITCH_MACROS = ('XNU_ARMCPU', 'XNU_ARM_DT_PLATFORM', 'XNU_NATIVE_ARCH_TIMER', 'XNU_NATIVE_PAN',
                 'XNU_SOURCE_CORECRYPTO14', 'XNU_NATIVE_CS_HASH_CACHE', 'XNU_ARM64_16K_PAGES',
                 'XNU_BOOT_PROGRESS', 'XNU_SOURCE_PTHREAD')
DRIVER_FLAGS = ('-xc++', '--driver-mode=g++', '-xassembler-with-cpp', '-Wno-elaborated-enum-base',
                '-Xclang', '-fno-odr-hash-protocols', '-Wno-error=allocator-wrappers')
DRIVER_PREFIXES = ('-clang-vendor-feature=', '-mlinker-version=', '--target=', '-mllvm')
DROP_WITH_VALUE = ('-D', '-U', '-I', '-include', '-o', '-MF', '-MJ', '-MT', '-MQ', '-xc', '-x')
DROP_FLAGS = ('-c', '-MD', '-MP', '-M', '-MMD')
# MakeInc.kernel:226 runs the PRE_LTO ld -r without the platform minimum, which
# ld refuses for arm64e iOS objects (native-lto/slice4 probe rc=1 -> rc=0).
LDFLAGS_KERNEL_LTO = '-miphoneos-version-min=27.2 -Wl,-mllvm,-inline-threshold=100'
PRE_LTO_GOAL = '''.PHONY: marble_pre_lto
marble_pre_lto:
\t@$(LOG_LTO) "core objects"
\t$(_v)files="$$($(CAT) $(addprefix $(TARGET)/,$(foreach component,$(COMPONENT_LIST),$(component)/$(CURRENT_KERNEL_CONFIG)/$(component).filelist))) lastkerneldataconst.o lastkernelconstructor.o nonlto.o version.o"; \\
\tfor ofile in $$files; \\
\tdo \\
\t\thdr=$$(od -An -N 4 -t x4 $$ofile); \\
\t\tif [ $$hdr = "0b17c0de" ]; \\
\t\t\tthen \\
\t\t\t\tif [ -z "$$lto" ]; \\
\t\t\t\t\tthen \\
\t\t\t\t\t\tlto="$$ofile"; \\
\t\t\t\t\telse \\
\t\t\t\t\t\tlto="$$(printf '%s\\n%s' "$$lto" "$$ofile")"; \\
\t\t\t\t\tfi; \\
\t\t\t\telse \\
\t\t\t\t\tif [ -z "$$nonlto" ]; \\
\t\t\t\t\t\tthen \\
\t\t\t\t\t\t\tnonlto="$$ofile"; \\
\t\t\t\t\t\telse \\
\t\t\t\t\t\t\tnonlto="$$(printf '%s\\n%s' "$$nonlto" "$$ofile")"; \\
\t\t\t\t\tfi; \\
\t\t\t\tfi; \\
\tdone; \\
\tprintf '%s\\n' "$$lto" >ltolink.filelist; \\
\tprintf '%s\\n' "$$nonlto" >nonltolink.filelist
\t$(_v)$(LD) $($(addsuffix $(CURRENT_ARCH_CONFIG),ARCH_FLAGS_)) -r nonlto.o -filelist ltolink.filelist $(LDFLAGS_KERNEL_LTO) -Wl,-object_path_lto,$(TARGET)/justlto.o -o $(TARGET)/justlto.tmp.o
'''


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def git(repo, *args, binary=False):
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, check=True)
    return result.stdout if binary else result.stdout.decode().strip()


def check_pins(unixnu, apple):
    for repo, pin in ((unixnu, UNIXNU_PIN), (apple, APPLE_PIN)):
        head = git(repo, 'rev-parse', 'HEAD')
        if head != pin:
            raise ValueError(f'{repo}: expected {pin}, got {head}')


def replay(unixnu, apple, dest):
    """Replay the pinned sources and every board patch into *dest*."""
    if dest.exists():
        raise FileExistsError(f'{dest}: replay destination already exists')
    dest.parent.mkdir(parents=True, exist_ok=True)
    script = f'cp -R . {shlex.quote(str(dest))}'
    subprocess.run([sys.executable, str(REPLAY), str(unixnu), str(apple), '--', 'bash', '-ec', script],
                   check=True)
    if not (dest / 'makedefs/MakeInc.kernel').is_file():
        raise ValueError(f'{dest}: replay did not produce an XNU source tree')
    return dest


def stage_headers(source, apple_headers, libdispatch):
    """Add the pinned public headers the board profile selects."""
    if git(apple_headers, 'rev-parse', 'HEAD') != TRUSTCACHE_PIN:
        raise ValueError(f'{apple_headers}: expected {TRUSTCACHE_TAG} ({TRUSTCACHE_PIN})')
    trust = 'EXTERNAL_HEADERS/TrustCache'
    archive = git(apple_headers, 'archive', TRUSTCACHE_PIN, trust, binary=True)
    subprocess.run(['tar', 'xf', '-'], cwd=source, input=archive, check=True)
    for name in sorted(p.name for p in (source / trust).glob('*.h')):
        blob = git(apple_headers, 'rev-parse', f'{TRUSTCACHE_PIN}:{trust}/{name}')
        if git(source, 'hash-object', f'{trust}/{name}') != blob:
            raise ValueError(f'{trust}/{name}: blob differs from {TRUSTCACHE_TAG}')
    header = Path(libdispatch) / 'os/firehose_buffer_private.h'
    if digest(header) != FIREHOSE_HEADER_SHA256:
        raise ValueError(f'{header}: unexpected libdispatch header')
    target = source / 'EXTERNAL_HEADERS/os/firehose_buffer_private.h'
    target.parent.mkdir(parents=True, exist_ok=True)
    # bsd/kern/subr_log.c and libkern OSKext/log want the kernel slice of the header.
    result = subprocess.run(['unifdef', *FIREHOSE_UNIFDEF, str(header)], capture_output=True)
    if result.returncode not in (0, 1):
        raise RuntimeError(f'{header}: unifdef failed: {result.stderr.decode()}')
    target.write_bytes(result.stdout)
    if digest(target) != FIREHOSE_STAGED_SHA256:
        raise ValueError(f'{target}: unexpected staged firehose header')
    return [trust] + ['EXTERNAL_HEADERS/os/firehose_buffer_private.h']


def rewrite(path, replacements):
    text = path.read_text()
    original = text
    for old, new in replacements:
        text = text.replace(old, new)
    if text != original:
        path.write_text(text)


def recorded_roots(tokens):
    """The `<work>/src` and `<work>/obj` roots the seed's records were built under."""
    roots = {}
    for token in tokens:
        for name in ('src', 'obj'):
            marker = f'/{name}/'
            index = token.find(marker)
            if index > 0:
                roots.setdefault(name, set()).add(token[:index + len(marker)])
    for name, found in roots.items():
        if len(found) != 1:
            raise ValueError(f'ambiguous recorded {name} roots: {sorted(found)}')
    return {name: found.pop() for name, found in roots.items()}


def records_of(objroot):
    """The seed records that name absolute paths."""
    return [path for pattern in ('*.d', '*.cpd', '*.json') for path in objroot.rglob(pattern)]


def record_tokens(objroot):
    """Every absolute path the seed's records mention."""
    tokens = set()
    for path in records_of(objroot):
        tokens.update(re.findall(r'/[^\s\\:"]+', path.read_text()))
    return tokens


def relocate(objroot, source, roots):
    """Point the seed's recorded source and object paths at this tree."""
    records = records_of(objroot)
    if not roots:
        raise ValueError(f'{objroot}: no recorded source or object paths')
    pairs = [(roots[name], str(target) + '/') for name, target in (('src', source), ('obj', objroot))
             if name in roots]
    for path in records:
        rewrite(path, pairs)
    return pairs


def seed_objects(seed, objroot):
    """Copy the seed object tree and point its recorded paths at this tree."""
    if objroot.exists():
        raise FileExistsError(f'{objroot}: object tree already exists')
    objroot.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(['cp', '-cR', str(Path(seed) / 'obj'), str(objroot)], check=True)
    return objroot


def dependencies(depfile):
    """The prerequisites of a make .d file, ignoring its trailing empty rules."""
    lines = depfile.read_text().splitlines()
    if not lines:
        return []
    tokens = lines[0].partition(':')[2].rstrip().removesuffix('\\').split()
    for line in lines[1:]:
        stripped = line.rstrip()
        if stripped.endswith('\\'):
            tokens.extend(stripped[:-1].split())
            continue
        if ':' not in stripped:
            tokens.extend(stripped.split())
        break
    return [Path(token) for token in tokens]


def unit_depfiles(base):
    return sorted(set(base.rglob('*.d')) | set(base.rglob('*.cpd')))


def unit_object(depfile):
    return depfile.with_suffix('.o' if depfile.suffix == '.d' else '.cpo')


def linked_units(base):
    path = base / 'link.filelist'
    if not path.is_file():
        return None
    marker = 'RELEASE_ARM64_BCM2837/'
    units = set()
    for line in path.read_text().splitlines():
        index = line.find(marker)
        if index >= 0:
            units.add(base / line[index + len(marker):])
    return units


def read_compile_args(path):
    """The last clang JSON compile record in a -MJ output file."""
    text = path.read_text()
    decoder = json.JSONDecoder()
    args, pos = None, 0
    while pos < len(text):
        while pos < len(text) and text[pos] in ' \t\r\n,':
            pos += 1
        if pos >= len(text):
            break
        obj, pos = decoder.raw_decode(text, pos)
        if isinstance(obj, dict) and isinstance(obj.get('arguments'), list):
            args = obj['arguments']
    if args is None:
        raise ValueError(f'{path}: no compile arguments')
    return args


def normalize_args(args, roots):
    """Compare compile commands independent of roots and driver-only flags."""
    roots = tuple(sorted({str(root).rstrip('/') + '/' for root in roots}, key=len, reverse=True))
    out, index = [], 0

    def normalize_path(value):
        for root in roots:
            value = value.replace(root, '<ROOT>/')
        return value

    while index < len(args):
        token = args[index]
        if token in ('-D', '-U', '-I'):
            if index + 1 < len(args):
                out.append(token + normalize_path(args[index + 1]))
            index += 2
            continue
        if token.startswith(('-I', '-D', '-U')):
            out.append(token[:2] + normalize_path(token[2:]))
            index += 1
            continue
        if token in DROP_WITH_VALUE:
            index += 2
            continue
        if token in DROP_FLAGS:
            index += 1
            continue
        if token in DRIVER_FLAGS or token.startswith(DRIVER_PREFIXES):
            index += 1
            continue
        if any(root in token for root in roots):
            index += 1
            continue
        if not token.startswith('-') and ('/' in token or token.endswith(
                ('.c', '.cpp', '.s', '.S', '.o', '.cpo', '.json', '.d', '.h', '.ii'))):
            index += 1
            continue
        token = token.replace('-miphoneos-version-min=', '-mios-version-min=')
        token = {'-flto': '-flto=full',
                 '-fno-c++-static-destructors': '-fc++-static-destructors=none'}.get(token, token)
        out.append(token)
        index += 1
    return out


def arg_signature(args, roots):
    normalized = normalize_args(args, roots)
    return tuple(sorted(normalized)), tuple(
        token for token in normalized if token.startswith(('-D', '-U')))


def expected_commands(base, source, objroot, switches):
    """The compile command make would run for every existing object."""
    linked = linked_units(base)
    groups = {}
    for depfile in unit_depfiles(base):
        obj = unit_object(depfile)
        if obj.is_file() and (obj.with_suffix(obj.suffix + '.json').is_file()
                              or (linked is not None and obj in linked)):
            groups.setdefault(obj.parent, set()).add(obj.name)
    expected = {}
    for folder, names in sorted(groups.items()):
        if folder == base:
            part, makefile, cwd = '.', source / 'Makefile', base
        else:
            part, makefile, cwd = folder.parent.name, folder / 'Makefile', folder
        goals = sorted(names)
        result = make(part, makefile, cwd, source, objroot, goals, switches,
                      options=('-n', '-B'), capture=True)
        if result.returncode:
            raise RuntimeError(f'{part}: make -n failed: {result.stderr.strip()}')
        pending = None
        for line in result.stdout.splitlines():
            match = re.match(r'printf\s+"%15s %s\\n"\s+"[^"]+"\s+"([^"]+)"', line)
            if match:
                pending = match.group(1)
                continue
            if pending in names and line.startswith('/') and '/clang' in line:
                try:
                    tokens = shlex.split(line)
                except ValueError:
                    tokens = []
                if tokens and Path(tokens[0]).name.startswith('clang'):
                    expected[folder / pending] = tokens
                    pending = None
        missing = [name for name in goals if folder / name not in expected]
        if missing:
            raise RuntimeError(f'{part}: make -n produced no compile command for {missing[:5]}')
    return expected


def stale_units(base, seed_src, source, recorded, expected=None, switches=None):
    """Units whose dependencies or compile arguments differ from the replay."""
    cached, stale = {}, set()
    objroot = base.parent if base.name == 'RELEASE_ARM64_BCM2837' else base
    roots = {str(recorded).rstrip('/') + '/', str(source).rstrip('/') + '/',
             str(seed_src).rstrip('/') + '/', str(objroot).rstrip('/') + '/'}
    linked = linked_units(base) if expected is not None else None
    for depfile in unit_depfiles(base):
        obj = unit_object(depfile)
        if not obj.is_file():
            continue
        record = obj.with_suffix(obj.suffix + '.json')
        if expected is not None and not record.is_file() and (
                linked is None or obj not in linked):
            continue
        prefix = str(recorded).rstrip('/') + '/'
        source_path = None
        for path in dependencies(depfile):
            text = str(path)
            if not text.startswith(prefix):
                continue
            relative = text[len(prefix):]
            if source_path is None:
                source_path = source / relative
            if relative not in cached:
                current, previous = source / relative, seed_src / relative
                cached[relative] = (current.is_file() and previous.is_file()
                                    and digest(current) == digest(previous))
            if not cached[relative]:
                stale.add(obj)
                break
        if obj in stale:
            continue
        if switches is not None and source_path is not None and (
                not source_path.is_file()
                or any(macro in source_path.read_text(errors='ignore') for macro in SWITCH_MACROS)):
            stale.add(obj)
            continue
        if expected is not None:
            exp = expected.get(obj)
            if exp is None or not record.is_file():
                stale.add(obj)
                continue
            try:
                recorded_args = read_compile_args(record)
            except (OSError, ValueError):
                stale.add(obj)
                continue
            if arg_signature(recorded_args, roots) != arg_signature(exp, roots):
                stale.add(obj)
    return stale


def switch_settings(defconfig=DEFCONFIG):
    """Translate marble_defconfig XNU switches into make flags and archives."""
    sys.path.insert(0, str(BOARD / 'shared/source/scripts'))
    from unixnu.config import parse_config  # noqa: PLC0415  # pyright: ignore[reportMissingImports]

    values = parse_config(Path(defconfig).read_text())
    known = {'XNU_BUILD_ARCHIVES', 'XNU_SOURCE_CORECRYPTO14', 'XNU_SOURCE_PTHREAD',
             'XNU_ARM_DT_PLATFORM', 'XNU_ARMCPU', 'XNU_NATIVE_ARCH_TIMER', 'XNU_NATIVE_PAN',
             'XNU_ARM64_16K_PAGES', 'XNU_NATIVE_CS_HASH_CACHE', 'XNU_CRYPTO_BOOTSTRAP',
             'XNU_BOOT_PROGRESS'}
    unknown = sorted(set(values) - known)
    if unknown:
        raise ValueError(f'{defconfig}: unhandled XNU switches: '
                         + ', '.join(f'CONFIG_{name}' for name in unknown))

    def flag(name, default=False):
        value = values.get(name, default)
        if not isinstance(value, bool):
            raise ValueError(f'CONFIG_{name} must be y or n')
        return value

    def integer(name, default=0):
        value = values.get(name, default)
        if isinstance(value, bool):
            value = int(value)
        if value not in (0, 1):
            raise ValueError(f'CONFIG_{name} must be 0 or 1')
        return value

    build_archives = flag('XNU_BUILD_ARCHIVES')
    corecrypto = flag('XNU_SOURCE_CORECRYPTO14')
    pthread = flag('XNU_SOURCE_PTHREAD')
    arm_dt = flag('XNU_ARM_DT_PLATFORM')
    armcpu = flag('XNU_ARMCPU')
    timer = flag('XNU_NATIVE_ARCH_TIMER', armcpu)
    pan = flag('XNU_NATIVE_PAN')
    pages16k = flag('XNU_ARM64_16K_PAGES')
    cs_hash_cache = flag('XNU_NATIVE_CS_HASH_CACHE')
    bootstrap = values.get('XNU_CRYPTO_BOOTSTRAP', 'source')
    if not isinstance(bootstrap, str) or bootstrap not in ('source', 'prelinked'):
        raise ValueError('CONFIG_XNU_CRYPTO_BOOTSTRAP must be source or prelinked')
    boot_progress = integer('XNU_BOOT_PROGRESS')
    if pthread and not corecrypto:
        raise ValueError('CONFIG_XNU_SOURCE_PTHREAD requires CONFIG_XNU_SOURCE_CORECRYPTO14')
    if timer and not armcpu:
        raise ValueError('CONFIG_XNU_NATIVE_ARCH_TIMER requires CONFIG_XNU_ARMCPU')
    if bootstrap == 'prelinked' and not corecrypto:
        raise ValueError('CONFIG_XNU_CRYPTO_BOOTSTRAP=prelinked requires CONFIG_XNU_SOURCE_CORECRYPTO14')
    cflags = (f'-DXNU_NATIVE_PAN={int(pan)}', f'-DXNU_SOURCE_CORECRYPTO14={int(corecrypto)}',
              f'-DXNU_BOOT_PROGRESS={boot_progress}', f'-DXNU_ARM64_16K_PAGES={int(pages16k)}',
              f'-DXNU_ARMCPU={int(armcpu)}', f'-DXNU_ARM_DT_PLATFORM={int(arm_dt)}')
    objects = {}

    def add(name, variable, flags):
        objects.setdefault(name, {})[variable] = ' '.join(flags)

    for name in ('copyio.o', 'pcb.o', 'platform_tests.o'):
        add(name, 'CFLAGS_ADD', ['-march=armv8.1-a'] if pan else [])
    add('prng_random.o', 'CFLAGS_ADD', ['-UXNU_SOURCE_CORECRYPTO14'] if bootstrap == 'prelinked' else [])
    add('ubc_subr.o', 'CFLAGS_ADD', [f'-DXNU_NATIVE_CS_HASH_CACHE={int(cs_hash_cache)}'])
    add('start.o', 'SFLAGS_ADD', [f'-DXNU_NATIVE_ARCH_TIMER={int(timer)}'])
    archives = []
    if build_archives:
        archives += ['marble-gpu', 'marble-boot', 'marble-storage']
    if armcpu:
        archives += ['armcpu']
    if arm_dt:
        archives += ['armdt-platform']
    if pthread:
        archives += ['pthread']
    # Prelinked bootstrap starts com.apple.kec.corecrypto; the source provider is not linked.
    if corecrypto and bootstrap == 'source':
        archives += ['corecrypto']
    return {'cflags': cflags, 'objects': objects, 'archives': tuple(archives)}


def board_vars(objroot, part, source, switches):
    """The BUILD_LTO=1 RELEASE ARM64 BCM2837 make variables for one component."""
    base = objroot / 'RELEASE_ARM64_BCM2837'
    config = 'RELEASE^ARM64^BCM2837'
    return {
        'VERBOSE': 'YES', 'SDKROOT': 'iphoneos', 'OBJROOT': str(objroot),
        'SYMROOT': str(objroot.parent.parent / 'ios-sym'), 'DSTROOT': str(objroot.parent.parent / 'ios-dst'),
        'ARCH_CONFIGS': 'ARM64', 'MACHINE_CONFIGS': 'BCM2837', 'KERNEL_CONFIGS': 'RELEASE',
        'CURRENT_KERNEL_CONFIG': 'RELEASE', 'CURRENT_ARCH_CONFIG': 'ARM64',
        'CURRENT_MACHINE_CONFIG': 'BCM2837', 'CURRENT_BUILD_CONFIG': config,
        'PRIMARY_BUILD_CONFIGS': config, 'BUILD_CONFIGS': config,
        'TARGET': str(base if part == '.' else base / part), 'OBJPATH': str(base),
        'SOURCE': f'{source}/' if part == '.' else f'{source}/{part}/',
        'RELATIVE_SOURCE_PATH': '.' if part == '.' else f'./{part}/conf',
        'ARCH_STRING_FOR_CURRENT_MACHINE_CONFIG': 'arm64e',
        'LARGE_MEMORY_DEFINE': '-UARM_LARGE_MEMORY',
        'ARM64_LINK_ADDR': '0xfffffff007004000', 'ARM64_PLKSEG_ADDR': '0xfffffff004004000',
        'DEPLOYMENT_TARGET_FLAGS': '-miphoneos-version-min=27.2 -DXNU_TARGET_OS_IOS',
        'DEPLOYMENT_LINKER_FLAGS': '-Wl,-ios_version_min,27.2',
        'RC_DARWIN_KERNEL_VERSION': '25.5.0', 'RC_ProjectSourceVersion': '12377.121.6',
        'BUILD_LTO': '1', 'BOUND_CHECKS': '0', 'BUILD_WERROR': '0', 'MAKEJOBS': '-j1',
        'CFLAGS_EXTRA': ' '.join((FLAGS, *switches['cflags'])),
        'XNU_KERNEL_CHAINED_FIXUPS': '1',
    }


def make(part, makefile, cwd, source, objroot, goals, switches, extra=None, options=(),
         capture=False):
    variables = board_vars(objroot, part, source, switches)
    for name, settings in switches['objects'].items():
        for variable, value in settings.items():
            variables[f'{name}_{variable}'] = value
    variables.update(extra or {})
    env = {key: value for key, value in os.environ.items()
           if key not in ('MAKEFLAGS', 'MFLAGS', 'MAKEFILES', 'CPATH', 'C_INCLUDE_PATH',
                          'CPLUS_INCLUDE_PATH', 'KERNEL_SDKROOT', 'AVAIL_TOOL_ROOT')}
    env.update(LC_ALL='C', VERSDIR=str(source), SRCROOT=str(source),
               TMPDIR=str(objroot.parent.parent / 'tmp'))
    Path(env['TMPDIR']).mkdir(parents=True, exist_ok=True)
    command = ['make', '-r', '-j1', '-f', str(makefile), *options,
               *(f'{key}={value}' for key, value in variables.items())]
    return subprocess.run([*command, *goals], cwd=cwd, env=env, check=False,
                          capture_output=capture, text=capture)


def configure(objroot, source):
    """Run doconf for every component so each Makefile names this source tree."""
    target = objroot / 'RELEASE_ARM64_BCM2837'
    env = dict(os.environ, OBJROOT=str(objroot), SRCROOT=str(source))
    for part in COMPONENTS:
        folder = target / part / 'RELEASE'
        folder.mkdir(parents=True, exist_ok=True)
        subprocess.run([str(source / 'SETUP/config/doconf'), '-c', '-cpu', 'arm64', '-soc', 'bcm2837',
                        '-platform', 'iPhoneOS', '-d', str(folder), '-s', str(source / part / 'conf'),
                        '-m', str(source / 'config'), 'RELEASE'], cwd=source, env=env, check=True)
        for name in ('Makefile', 'config.RELEASE_ARM64', 'meta_features.h'):
            if not (folder / name).stat().st_size:
                raise ValueError(f'{folder / name}: empty doconf output')
    return target


def compile_units(base, source, objroot, units, switches):
    """Rebuild the given objects with XNU's own component make rules."""
    groups = {}
    for obj in sorted(units):
        groups.setdefault(obj.parent, set()).add(obj.name)
    for folder, names in sorted(groups.items()):
        if folder == base:
            part, makefile, cwd = '.', source / 'Makefile', base
        else:
            part, makefile, cwd = folder.parent.name, folder / 'Makefile', folder
        goals = sorted(names)
        result = make(part, makefile, cwd, source, objroot, goals, switches)
        if result.returncode:
            raise RuntimeError(f'{part}: rebuild failed: {goals}')
    return sorted(units)


def link_records(objroot, source, tmp, switches):
    """Write .LDFLAGS, the PRE_LTO core archive and .linkarchives."""
    target = objroot / 'RELEASE_ARM64_BCM2837'
    config_makefile = source / 'config/Makefile'
    exports = [f'{target}/all-kpi.exp', f'{target}/all-alias.exp', f'{target}/symbolsets.plist']
    result = make('.', config_makefile, source, source, objroot, exports, switches,
                  {'SOURCE': f'{source}/config/'})
    if result.returncode:
        raise RuntimeError('config/Makefile export lists failed')
    filelists = []
    for part in COMPONENTS:
        folder = target / part / 'RELEASE'
        if make(part, folder / 'Makefile', folder, source, objroot,
                [f'{part}.filelist'], switches).returncode:
            raise RuntimeError(f'{part}.filelist failed')
        filelists.append(folder / f'{part}.filelist')
    goal = tmp / 'pre-lto.mk'
    goal.parent.mkdir(parents=True, exist_ok=True)
    goal.write_text(PRE_LTO_GOAL)
    result = make('.', source / 'Makefile', target, source, objroot, ['marble_pre_lto'], switches,
                  {'LDFLAGS_KERNEL_LTO': LDFLAGS_KERNEL_LTO}, options=('-f', str(goal)))
    if result.returncode:
        raise RuntimeError('PRE_LTO ld -r failed')
    tree = objroot.parents[2]
    parts = []
    for family in switches['archives']:
        if family == 'pthread':
            parts.append(f'-Wl,-force_load,{tree}/build/libpthread-kernel/libpthread_kernel.a')
        elif family == 'corecrypto':
            parts.append(f'-Wl,-force_load,{tree}/build/corecrypto-2023/libcorecrypto_kernel_noasm-namespaced.a')
        else:
            parts.append(f'-Wl,-force_load,{tree}/build/{family}/{ARCHIVES[family]}')
    parts.append(f'-L{tree}/.cache/fakeroot/usr/local/lib/kernel -lfirehose_kernel')
    archives = ' '.join(parts)
    name = 'mach.release.bcm2837'
    # The -o below hides newer objects from make, so an existing archive would be kept.
    if (target / f'{name}.link').exists():
        shutil.rmtree(target / f'{name}.link')
    result = make('.', source / 'Makefile', target, source, objroot,
                  [f'{target}/{name}.link/{name}.a'], switches,
                  {'LD_KERNEL_ARCHIVES': archives},
                  options=('-o', str(target / f'{name}.unstripped')))
    if result.returncode:
        raise RuntimeError('MakeInc.kernel link archive rule failed')
    (target / 'link.filelist').write_text(''.join(path.read_text() for path in filelists))
    return target / '.LDFLAGS', target / f'{name}.link' / f'{name}.a', target / f'{name}.link' / f'{name}.linkarchives'


def materialize(output, tree, source, objroot):
    """Expose the 16K build tree kernel_toolchain and prelink read."""
    base = Path(output) / 'build/xnu-16k'
    base.mkdir(parents=True, exist_ok=True)
    for name, target in (('source', source), ('obj', objroot)):
        link = base / name
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(target)
    return base


def check_layout(tree, objroot, records):
    """Fail unless the paths the kernel scripts read all exist."""
    try:
        templates = json.loads((BOARD / 'scripts/compile_recipes.json').read_text())['templates']
    except (OSError, ValueError) as exc:
        raise ValueError(f'Invalid compile recipes: {exc}') from exc
    required = [tree / relative for relative in templates.values()] + list(records)
    required += [records[0].parent / 'mach.release.bcm2837.link/mach.release.bcm2837.exp',
                 objroot / 'RELEASE_ARM64_BCM2837/osfmk/RELEASE/thread.o.json']
    missing = [path for path in required if not Path(path).is_file()]
    device_header = objroot / 'RELEASE_ARM64_BCM2837/osfmk/RELEASE/device/device_server.h'
    if not device_header.is_file():
        missing.append(device_header)
    else:
        for line in device_header.read_text(errors='replace').splitlines():
            if line.startswith('#define') and 'iokit_MSG_COUNT' in line:
                if int(line.split()[-1]) <= 0:
                    raise ValueError(f'{device_header}: empty IOKit MIG subsystem ({line.strip()}); regenerate with -DIOKIT')
                break
        else:
            raise ValueError(f'{device_header}: missing iokit_MSG_COUNT definition')
    if not (tree / '.cache/xnu-work/osfmk').is_dir():
        missing.append(tree / '.cache/xnu-work/osfmk')
    if missing:
        raise ValueError('missing tree outputs: ' + ', '.join(str(path) for path in missing))
    return True


def build(output, seed, unixnu, apple, apple_headers, libdispatch, defconfig=DEFCONFIG):
    output = Path(output).resolve()
    tree = output / 'inputs/sdk/tree'
    objroot = tree / 'build/xnu/ios-release-obj'
    source = tree / '.cache/xnu-work'
    switches = switch_settings(defconfig)
    check_pins(unixnu, apple)
    replay(unixnu, apple, source)
    stage_headers(source, apple_headers, libdispatch)
    seed = Path(seed).resolve()
    seed_objects(seed, objroot)
    roots = recorded_roots(record_tokens(objroot))
    relocate(objroot, source, roots)
    configure(objroot, source)
    target = objroot / 'RELEASE_ARM64_BCM2837'
    expected = expected_commands(target, source, objroot, switches)
    stale = stale_units(target, seed / 'src', source, source,
                        expected=expected, switches=switches)
    # A seed object tree may carry a device_server.h generated without IOKIT; regenerate it so
    # check_layout sees the real IOKit MIG subsystem instead of a stale empty header.
    mig_dir = target / 'osfmk/RELEASE'
    device_header = mig_dir / 'device/device_server.h'
    def mig_valid(path):
        if not path.is_file():
            return False
        for line in path.read_text(errors='replace').splitlines():
            if line.startswith('#define') and 'iokit_MSG_COUNT' in line:
                return int(line.split()[-1]) > 0
        return False
    if not mig_valid(device_header):
        for rel in ('device/device_server.h', 'device/device_server.c', 'device_server.o',
                    'device_server.d', 'device_server.o.json'):
            path = mig_dir / rel
            if path.exists():
                path.unlink()
        if make('osfmk', mig_dir / 'Makefile', mig_dir, source, objroot,
                ['build_all_recurse_into_device'], switches).returncode:
            raise RuntimeError('device MIG header regeneration failed')
        if not mig_valid(device_header):
            raise RuntimeError('device MIG header still lacks the IOKit subsystem')
        stale.add(mig_dir / 'device_server.o')
    compile_units(target, source, objroot, stale, switches)
    tmp = output / 'build/xnu-ios-tmp'
    records = link_records(objroot, source, tmp, switches)
    materialize(output, tree, source, objroot)
    check_layout(tree, objroot, records)
    return {'tree': tree, 'xnu_16k': Path(output) / 'build/xnu-16k', 'objects': objroot,
            'rebuilt': [str(path.relative_to(objroot)) for path in sorted(stale)],
            'records': [str(path) for path in records]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT, help='UniXNU_marble output root')
    parser.add_argument('--seed', type=Path, required=True,
                        help='previous work directory holding src/ and obj/')
    parser.add_argument('--unixnu', type=Path, required=True, help='pinned UniXNU checkout')
    parser.add_argument('--apple', type=Path, required=True, help='pinned Apple xnu checkout')
    parser.add_argument('--apple-headers', type=Path, required=True,
                        help=f'{TRUSTCACHE_TAG} checkout supplying EXTERNAL_HEADERS/TrustCache')
    parser.add_argument('--libdispatch', type=Path, required=True,
                        help='libdispatch checkout supplying os/firehose_buffer_private.h')
    parser.add_argument('--defconfig', type=Path, default=DEFCONFIG,
                        help='board defconfig supplying XNU switches')
    args = parser.parse_args()
    result = build(args.output, args.seed, args.unixnu, args.apple, args.apple_headers,
                   args.libdispatch, args.defconfig)
    for key, value in result.items():
        print(f'{key}: {value}')


if __name__ == '__main__':
    main()
