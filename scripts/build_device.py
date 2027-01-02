"""Build the marble kernel, complete runtime and RootStage image."""
import hashlib
import json
import os
import plistlib
import re
import runpy
import shutil
import struct
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import build_board as board
import kernel_toolchain as k
import marble_bluetooth as bt
import marble_video as video
from build_marble_firmware import build as build_firmware
from build_marble_haptics import build_driver
from build_marble_wifi import build as build_wifi
from cellular import LABEL as CELLULAR
from cellular import build_agent
from cellular import job as cellular_job
from marble_wifi_userspace import build as build_supplicant
from marble_wifi_userspace import sign as sign_supplicant
from target import (
    BUILD,
    DEVICE,
    INPUTS,
    IOS_TARGET,
    KERNEL,
    OS_VOLUME,
    OUTPUT,
    PAGE_SIZE,
    SDK,
    SYSTEM,
    WORKSPACE,
    XNU_16K_DIR,
    boot_runtime_script,
    digest,
    save,
)

base = INPUTS / 'runtime'
work = BUILD / 'kernel'
runtime = BUILD / 'runtime'
system = OS_VOLUME


def _seed_archives():
    for src in (INPUTS/'kernel').glob('lib*.a'):
        if src.name == 'libMarbleBoot.a':
            continue
        dst = work / src.name
        if not dst.is_file() or src.stat().st_mtime_ns > dst.stat().st_mtime_ns:
            shutil.copy2(src, dst)


def _prepare_staged_archive(name, stage_dir):
    """Seed a temporary archive path so a failed rebuild never clobbers work/name."""
    dst = stage_dir / name
    seed = INPUTS / 'kernel' / name
    if seed.is_file():
        shutil.copy2(seed, dst)
    return dst

def poster_provider_table(out=None):
    out = Path(out or work)
    cache = stock_launchd()
    register_posters(cache, None)
    prefixes = ('/System/Library/', '/Applications/')
    records = []
    for bundle, entry in sorted(cache['AppExtensions'].items()):
        info = entry['_infoPlist']
        point = (info.get('EXAppExtensionAttributes', {}).get('EXExtensionPointIdentifier')
                 or info.get('NSExtension', {}).get('NSExtensionPointIdentifier'))
        if (point != 'com.apple.posterkit.provider'
                or not bundle.startswith(prefixes)
                or '/..' in bundle):
            continue
        executable = entry['_executablePath']
        if executable != bundle + '/' + info['CFBundleExecutable']:
            raise ValueError(f'Unexpected poster executable: {executable}')
        records.append('    {' + json.dumps(info['CFBundleIdentifier']) + ', ' + json.dumps(executable) + '},')
    (out / 'MarblePosterProviders.inc').write_text('\n'.join(records) + '\n')


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise json.JSONDecodeError(f'{path}: {exc.msg}', exc.doc, exc.pos) from exc


def stock_bindings(abi, family):
    record = _read_json(abi.RECORDS / (family + '.json'))
    if record['kernelcache_sha256'] != KERNEL['kernel']['prelink']['kernelcache_sha256']:
        raise ValueError(f'{family} bindings refer to a different kernel collection')
    folder = work / family
    folder.mkdir(exist_ok=True)
    bindings = {symbol: int(value, 16) for symbol, value in record['bindings'].items()}
    objects = []
    for source in abi.emit_bindings(bindings, folder):
        obj = source.with_suffix('.o')
        abi.assemble(source, obj)
        objects.append(obj)
    return objects


RUNTIME_UNITS = ('runtime/MarbleExecutableDirectory27.c', 'runtime/MarbleImage4Monitor27.c',
                 'runtime/MarbleTrustQuery27.c', 'runtime/MarbleRootHidePolicy27.c',
                 'runtime/MarbleVfsPolicy27.c', 'MarbleSurfaceClock.c', 'MarbleSystemOS.c')
STORAGE_UNITS = ('MarbleRootDisk', 'MarbleUfs')


def storage_units(root=None, storage=None):
    root = Path(root or DEVICE)
    storage = Path(storage or SDK / 'marble-storage')
    units = [(storage / 'obj' / (name + '.command.json'), root / 'package' / (name + '.cpp'))
             for name in STORAGE_UNITS]
    units.append((storage / 'obj' / 'IOBlockStorageDevice.command.json',
                  storage / 'generated/IOBlockStorageDevice.cpp'))
    return units


def kernel_gpu_sources(work_dir=None, root=None):
    root = Path(root or DEVICE)
    work_dir = Path(work_dir or work)
    return board.gpu_sources(root / 'package', root / 'shared/sources', root / 'shared/sources',
                             work_dir / 'NativeAdrenoAccelerator.cpp')


def stage_kernel_inputs(out=None, voice_dir=None, bluetooth=False):
    """Stage every generated kernel input into *out*.

    Returns (units, cellular, audio, abi): the extra boot units, the (qcom, slots)
    pair and the build_ioaudio/audio_abi modules. kernel_build and
    generate_compile_records.py share this staging path.
    """
    out = Path(out or work)
    out.mkdir(parents=True, exist_ok=True)
    board.generate(out)
    import abi_headers
    abi_headers.generate(output=out)
    from marble_board_sources import prepare_board_sources
    prepare_board_sources(out)
    vendor_bin = SDK / 'sensor-work/registry/vendor.bin'
    vendor_inc = out / 'MarbleVendorData.inc'
    if not vendor_inc.is_file() or vendor_bin.stat().st_mtime_ns > vendor_inc.stat().st_mtime_ns:
        data = vendor_bin.read_bytes()
        lines = [f'static const uint8_t vendorBytes[{len(data)}] = {{']
        for i in range(0, len(data), 16):
            lines.append('    ' + ','.join(f'0x{b:02x}' for b in data[i:i+16]) + ',')
        lines.append('};')
        vendor_inc.write_text('\n'.join(lines) + '\n')
    poster_provider_table(out)
    voice = Path(voice_dir or os.environ.get(
        'MARBLE_VOICE_DIR', WORKSPACE / 'cache/marble-voice-local/packs'))
    extra_units, cellular, audio_mod, abi_mod = board.prepare_cellular(out, voice)
    units: list[tuple[Path | None, Path]] = []
    if bluetooth:
        units.extend(bt.kernel_units(board.BOOT))
    units.extend((board.BOOT / (Path(name).stem + '.command.json'), board.PKG / name)
                 for name in RUNTIME_UNITS)
    units.extend(extra_units)
    return units, cellular, audio_mod, abi_mod


def kernel_build(bluetooth=False):
    work.mkdir(parents=True, exist_ok=True)
    # Never reuse development controller objects in a subsequent default build.
    _seed_archives()
    extra_units, cellular, audio_mod, abi_mod = stage_kernel_inputs(work, bluetooth=bluetooth)
    units: list[tuple[Path | None, Path]] = list(board.board_sources()) + extra_units
    board.check_units(units)
    with ThreadPoolExecutor(max_workers=8) as pool:
        objects = list(pool.map(lambda u: board.compile_unit(u, cellular, incremental=True, bluetooth=bluetooth), units))
    functions, data = audio_mod.bindings(work, work / 'MarbleCodecDevice.o', cellular[1])
    for source in abi_mod.emit_bindings({**functions, **data}, work, 'ioa2'):
        obj = source.with_suffix('.o')
        abi_mod.assemble(source, obj)
        objects.append(obj)
    objects.extend(stock_bindings(abi_mod, 'marble-boot'))
    firmware = build_firmware(INPUTS / 'firmware/adsp2.mbn', INPUTS / 'firmware',
                              work / 'marble-firmware.o')
    # Build libMarbleBoot.a in a staging directory and atomically replace only on success.
    # Never delete a previously valid libMarbleBoot.a when staging or compilation fails.
    with tempfile.TemporaryDirectory(prefix='archive-stage-', dir=work) as td:
        staged_boot = _prepare_staged_archive('libMarbleBoot.a', Path(td))
        board.archive_replace(staged_boot, objects)
        board.archive_replace(staged_boot, [firmware])
        os.replace(staged_boot, work / 'libMarbleBoot.a')
    storage_pairs = storage_units()
    board.check_units(storage_pairs)
    with ThreadPoolExecutor(max_workers=8) as pool:
        storage_objs = list(pool.map(lambda u: board.compile_unit(u, cellular, incremental=True), storage_pairs))
    board.archive_replace(work / 'libMarbleStorage.a', storage_objs)
    gpu_sources = kernel_gpu_sources()
    gpu_units = [(k.gpu_record(source), source) for source in gpu_sources]
    board.check_units(gpu_units)
    with ThreadPoolExecutor(max_workers=8) as pool:
        gpu_objs = list(pool.map(lambda u: k.compile_source(*u, incremental=True), gpu_units))
    gpu_objs.extend(stock_bindings(abi_mod, 'marble-gpu'))
    board.archive_replace(work / 'libMarbleGpu.a', gpu_objs)
    arm_cpu_obj = k.compile_source(k.unit_record(board.BOOT / 'MarbleCpu.command.json', 'ArmCpu'),
                                   board.PKG / 'runtime/ArmCpu27.cpp', incremental=True)
    board.archive_replace(work / 'libArmCpu.a', [arm_cpu_obj])
    patched_dt = work / 'ArmDTPlatform.cpp'
    shutil.copyfile(board.SRC / 'ArmDTPlatform/ArmDTPlatform.cpp', patched_dt)
    subprocess.run(['patch', '-s', '-p0', str(patched_dt), str(DEVICE / 'patches/board/ArmDTPlatform.patch')], check=True)
    arm_dt_obj = k.compile_source(k.unit_record(board.BOOT / 'MarbleCpu.command.json', 'ArmDTPlatform'),
                                  patched_dt, incremental=False)
    board.archive_replace(work / 'libArmDTPlatform.a', [arm_dt_obj])
    _, wifi_archive = build_wifi(DEVICE / 'shared/sources/Ath12kWifi', work / 'wifi')
    core_archive = XNU_16K_DIR / 'obj/RELEASE_ARM64_BCM2837/mach.release.bcm2837.link/mach.release.bcm2837.a'
    k.link(('marble-gpu','marble-boot','marble-storage','armcpu','armdt-platform'), core_archive,
           extra_archives=(wifi_archive,))
    native = work/'kernel.native.macho'
    old = KERNEL['kernel']['linked_systemos_volume_uuid'].encode()
    new = SYSTEM['images']['Cryptex1,SystemOS']['volume_uuid'].encode()
    raw = native.read_bytes()
    if old != new:
        if raw.count(old) != 1:
            raise ValueError('Kernel SystemOS volume reference must be unique')
        native.write_bytes(raw.replace(old, new))
    fileset = work/'kernel.fileset.macho'
    subprocess.run([sys.executable,DEVICE/'scripts/prelink.py','--native',native,'--reference',native,
                    '--work',work/'prelink','--out',fileset],check=True)
    finish_kernel(fileset)

def finish_kernel(fileset):
    import patch_swap_end as swap
    sys.path.insert(0, str(DEVICE / 'shared/sources/XnuPrelink'))
    from kc_image import Image  # pyright: ignore[reportMissingImports]
    collection = Image(fileset.read_bytes())
    kernel = Image(collection.data, collection.entries['com.apple.kernel'][1])
    stub = next(section for section in kernel.sections
                if section['segment'] == '__TEXT_EXEC' and section['name'] == '__swap_end')
    swap.STUB_VA = stub['va']
    if swap.STUB_VA % 4 or len(swap._emit_stub()) > stub['size']:
        raise ValueError('Invalid SwapEnd adapter reservation')
    meta = _read_json(fileset.with_suffix('.json'))
    meta['swap_end'] = swap.patch_swap_end(fileset)
    meta['dyld_pins'] = {'skipped': True, 'reason': 'XNU_NATIVE_CS_HASH_CACHE=0'}
    old = b'/private/var/db/.marble-ls-bindfs-v4\0'
    fileset.write_bytes(fileset.read_bytes().replace(old,old.replace(b'v4',b'v9')))
    meta.update(ls_marker='v9',candidate_sha256=digest(fileset))
    save(fileset.with_suffix('.json'),meta)
    subprocess.run([sys.executable,DEVICE/'scripts/prepare_debug.py','--kernel',fileset,'--output',work/'kernel.release.macho'],check=True)

ANALYSIS_JOBS = {'com.apple.mediaanalysisd', 'com.apple.mediaanalysisd.service',
                 'com.apple.photoanalysisd',
                 'com.apple.bluetoothd', 'com.apple.bluetoothuserd',
                 'com.apple.bluetoothaudiod', 'com.apple.sensorkitd'}
BLUETOOTH_JOBS = bt.JOBS | {'com.apple.BlueTool'}


def register_posters(cache, files):
    metadata = system / 'System/Library/Posters/DownloadablePosterAppMetadata'
    providers = {}
    for path in metadata.glob('*.dpmb/Info.plist'):
        manifest = plistlib.loads(path.read_bytes())
        for preview in manifest['previews']:
            if preview['deviceClass'] == 'iPhone':
                providers[preview['extensionBundleIdentifier']] = manifest['CFBundleIdentifier']
    if not providers:
        raise ValueError('Missing iPhone poster metadata')
    staged = system / 'private/var/staged_system_apps'
    extensions = cache['AppExtensions']
    registered = {}
    for app, ext in re.findall(r'^    POSTER\((\w+), (\w+)\),',
                               (DEVICE / 'package/MarbleMetal.c').read_text(), re.MULTILINE):
        bundle = staged / f'{app}.app'
        source = bundle / 'Extensions' / f'{ext}.appex'
        info = plistlib.loads((source / 'Info.plist').read_bytes())
        parent = plistlib.loads((bundle / 'Info.plist').read_bytes())['CFBundleIdentifier']
        name = info['CFBundleIdentifier']
        exe = info['CFBundleExecutable']
        if (providers.get(name) != parent or not (source / exe).is_file() or
                info['EXAppExtensionAttributes']['EXExtensionPointIdentifier'] != 'com.apple.posterkit.provider'):
            raise ValueError(f'Invalid poster provider: {source}')
        target = '/System/Library/ExtensionKit/Extensions/' + source.name
        extensions[target] = {'_executablePath': target + '/' + exe, '_infoPlist': info}
        registered[name] = parent
        if files is None:
            continue
        # CoreFoundation discovers languages via .lproj directories even
        # when every string lives in the bundle's top-level .loctable files.
        for language in sorted(source.glob('*.lproj')):
            if language.is_dir():
                files[f'posters-local/{source.name}/{language.name}/'] = (0o755, b'')
        for path in sorted(source.rglob('*')):
            if not path.is_file():
                continue
            if path.is_symlink():
                raise ValueError(f'Unexpected symlink: {path}')
            rel = path.relative_to(source.parent).as_posix()
            # The large kaleidoscope textures come from the mounted, signed app.
            if path.suffix == '.art' and ext == 'KaleidoscopePoster':
                files['poster-art/' + path.name] = (0o644, struct.pack('<Q', path.stat().st_size))
            else:
                files['posters-local/' + rel] = (0o755 if path.name == exe else 0o644, path.read_bytes())
    if registered != providers:
        raise ValueError(f'Poster catalog mismatch: {providers.keys() ^ registered.keys()}')
    return sorted(registered)


def stock_launchd():
    return plistlib.loads((system/'System/Library/xpc/launchd.plist').read_bytes())


# Board launchd services with a producer in this tree: cellular.add_service and
# marble_wifi_userspace. The removed debug agent also owned marble.register-webkit
# and marble.debug; their /usr/libexec/marble-debug has no producer and neither
# job is on the boot path (RootWatchdogPolicy.c disables jobs by label, and the
# kernel only mounts xpc/ and bin/ overlays).
BOARD_JOBS = ('marble.cellular', 'wifi.supplicant')

# AppleAuthStore runtime components, staged from the worker build modules or
# reused from prebuilt manifests. Host tests point this at a fixture tree.
APPLE_AUTH_STAGING_ENV = 'MARBLE_APPLEAUTH_STAGING'
APPLE_AUTH_STAGING = DEVICE / 'outputs/UniXNU_marble/build/first-boot/appleauth-impl'
APPLE_AUTH_GROUPS = (
    ('compat', 'apple_auth_store', {
        'libunixnu_apple_auth_store.dylib': 'appleauth-lib/libunixnu_apple_auth_store.dylib',
        'libunixnu-ldid.dylib': 'appleauth-lib/libunixnu-ldid.dylib',
        'unixnu-anisetted': 'bin/unixnu-anisetted',
        'org.unixnu.anisetted.plist': 'daemons/org.unixnu.anisetted.plist',
    }, ('libunixnu_apple_auth_store.dylib', 'libunixnu-ldid.dylib',
        'unixnu-anisetted', 'org.unixnu.anisetted.plist')),
    ('daemons', 'apple_auth_daemons', {
        'unixnu-nacd': 'bin/unixnu-nacd',
        'unixnu-sapd': 'bin/unixnu-sapd',
        'org.unixnu.nacd.plist': 'daemons/org.unixnu.nacd.plist',
        'org.unixnu.sapd.plist': 'daemons/org.unixnu.sapd.plist',
    }, ('unixnu-nacd', 'org.unixnu.nacd.plist')),
)
APPLE_AUTH_MACHO = ('appleauth-lib/libunixnu_apple_auth_store.dylib',
                    'appleauth-lib/libunixnu-ldid.dylib',
                    'bin/unixnu-anisetted',
                    'bin/unixnu-nacd', 'bin/unixnu-sapd')

# Cryptex volumes are mounted from signed archives at boot, so their daemons
# resolve on device even though the extracted OS volume does not carry them.
CRYPTEX_PREFIXES = ('/System/Cryptexes/',)
# Board services are staged by the runtime addon, not the OS volume.
BOARD_JOB_PREFIX = 'org.unixnu.'
DISABLED_JOBS = []


def job_program(job):
    return job.get('Program') or (job.get('ProgramArguments') or [None])[0]


def job_program_present(program):
    """Return True when a LaunchDaemon executable ships on this image."""
    if program.startswith(CRYPTEX_PREFIXES):
        return True
    return (system / program.lstrip('/')).exists()


def disable_unrunnable_jobs(jobs):
    """Disable LaunchDaemons whose executable is absent from the image.

    launchd spawns MachServices jobs through /usr/libexec/xpcproxy, which
    exits EX_CONFIG (78) before exec when the job's program is missing. A
    KeepAlive job is then respawned every ThrottleInterval (10 s) forever.
    Marking the job Disabled keeps its plist but stops the crash loop and lets
    launchd report the Mach service as unavailable.
    """
    for job in sorted(jobs.values(), key=lambda item: str(item.get('Label'))):
        label = str(job.get('Label', ''))
        program = job_program(job)
        if not program or job.get('Disabled') or label.startswith(BOARD_JOB_PREFIX):
            continue
        if job_program_present(program):
            continue
        job['Disabled'] = True
        DISABLED_JOBS.append(label)


def configure_jobs(data, bluetooth=False):
    DISABLED_JOBS.clear()
    cache = stock_launchd()
    source = plistlib.loads(data)['LaunchDaemons']
    for label in BOARD_JOBS:
        name = 'org.unixnu.' + label
        key = '/System/Library/LaunchDaemons/' + name + '.plist'
        if key in cache['LaunchDaemons'] or source[key]['Label'] != name:
            raise ValueError(f'Unexpected board service: {key}')
        cache['LaunchDaemons'][key] = source[key]
    jobs = cache['LaunchDaemons']
    if bluetooth:
        for label in BLUETOOTH_JOBS:
            if sum(job.get('Label') == label for job in jobs.values()) != 1:
                raise ValueError(f'Expected one Bluetooth service: {label}')
    for label in sorted(ANALYSIS_JOBS - bt.JOBS if bluetooth else ANALYSIS_JOBS):
        key = '/System/Library/LaunchDaemons/' + label + '.plist'
        if jobs.pop(key)['Label'] != label:
            raise ValueError(key)
    if not bluetooth:
        # The stock BlueTool job must not run when the Bluetooth stack is disabled.
        key = '/System/Library/LaunchDaemons/com.apple.BlueTool.plist'
        if key in jobs and jobs.pop(key).get('Label') != 'com.apple.BlueTool':
            raise ValueError(key)
    # 24C101 ships servicesintelligenced with debug /tmp stdio paths. xpcproxy's
    # mkpath_np wrapper derives an empty parent from /dev/null (and rejects the
    # /tmp debug paths), exiting EX_CONFIG (78/0x4e00) every 10s. Removing both
    # keys lets xpcproxy use its built-in /dev/null default without mkpath.
    si_key = '/System/Library/LaunchDaemons/com.apple.servicesintelligenced.plist'
    if si_key in jobs:
        si_job = jobs[si_key]
        for field in ('StandardErrorPath', 'StandardOutPath'):
            si_job.pop(field, None)
    disable_unrunnable_jobs(jobs)
    return cache


def install_wallpapers(files, info):
    from prepare_wallpaper import wallpaper_resources
    identity = _read_json(DEVICE / 'profiles/wallpaper.json')
    resources, report = wallpaper_resources(system, identity, BUILD / 'wallpaper-cache')
    for key in list(files):
        if key.startswith(('wallpaper/', 'wp-local/')):
            del files[key]
    for key, value in resources.items():
        relative = key.removeprefix('wallpaper/')
        if key.endswith('/Wallpaper.plist'):
            metadata = plistlib.loads(value[1])
            screen = metadata['logicalScreenClass']
            folder = Path(key).parent.name
            model_specific = (folder.endswith('-' + identity['target_type'] + '.wallpaper')
                              and identity['product'] in metadata.get('productTypes', []))
            if screen != 'any' and (screen != report['screen'] or not (screen in folder or model_specific)):
                raise ValueError(f'Invalid wallpaper screen: {key}')
            for variants in metadata['assets'].values():
                for properties in variants.values():
                    for asset in properties.values():
                        if isinstance(asset, str) and asset.endswith('.ca'):
                            layer = str(Path(key).parent / asset / 'main.caml')
                            if layer not in resources:
                                raise ValueError(f'Missing wallpaper animation: {layer}')
        files['wp-local/' + relative] = value
    for language in sorted((system / 'Library/Wallpaper/Collections').glob('*.wallpaperCollection/*.lproj')):
        if language.is_dir():
            relative = language.relative_to(system / 'Library/Wallpaper')
            files[f'wp-local/{relative}/'] = (0o755, b'')
    info['wallpaper'] = report


def resign_addon_binaries(files, info, pagesize):
    """Re-sign non-Apple Mach-O binaries inside runtime.gpuaddon at pagesize and update retired/added CDHashes."""
    keep_hals = (
        'haptics-hal/MarbleHaptics.driver/MarbleHaptics',
        'wired-hal/MarbleHaptics.driver/MarbleHaptics',
    )
    bundle_prefix = 'addons/NativeAdrenoMetal.bundle/'
    rebuilt_skip = {
        bundle_prefix + 'NativeAdrenoMetal',
        bundle_prefix + 'MarblePhoneUI.dylib',
        bundle_prefix + 'MarbleRootHideHook.dylib',
        bundle_prefix + 'MarblePowerThreads.dylib',
    }
    retired = set()
    added = set()
    import tempfile
    with tempfile.TemporaryDirectory(prefix='resign-', dir=runtime) as td:
        tmp = Path(td)
        for key in sorted(files):
            if key in rebuilt_skip:
                continue
            if key.startswith(('haptics-hal/', 'wired-hal/')) and key not in keep_hals:
                continue
            mode, data = files[key]
            if len(data) < 4 or data[:4] not in (b'\xcf\xfa\xed\xfe', b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca'):
                continue
            bin_path = tmp / Path(key).name
            bin_path.write_bytes(data)
            bin_path.chmod(mode or 0o755)
            old = subprocess.run(['codesign', '--display', '--verbose=4', str(bin_path)],
                                 capture_output=True, text=True)
            if old.returncode:
                # Non-executable Apple payloads (for example fat Metal shader libraries) share
                # Mach-O magic but carry no code signature; they are not ours to re-sign.
                continue
            old_info = old.stderr
            old_hash_m = re.search(r'^CDHash=([0-9a-f]{40})$', old_info, re.MULTILINE)
            id_m = re.search(r'^Identifier=(.+)$', old_info, re.MULTILINE)
            ps_m = re.search(r'^Page size=(\d+)$', old_info, re.MULTILINE)
            if not old_hash_m or not id_m or not ps_m:
                raise RuntimeError(f'Missing codesign metadata for {key}:\n{old_info}')
            if key in keep_hals:
                def sdk_path(name):
                    return Path(subprocess.check_output(
                        ['xcrun', '--sdk', name, '--show-sdk-path'], text=True).strip())
                cdhash = build_driver(tmp, sdk_path('iphoneos'), sdk_path('macosx'))
                retired.add(bytes.fromhex(old_hash_m.group(1)))
                added.add(bytes.fromhex(cdhash))
                hal_prefix = key.rsplit('/', 1)[0]
                driver_dir = tmp / 'MarbleHaptics.driver'
                for path in sorted(driver_dir.rglob('*')):
                    if path.is_file():
                        rel = path.relative_to(driver_dir).as_posix()
                        file_mode = mode if rel == 'MarbleHaptics' else 0o644
                        files[f'{hal_prefix}/{rel}'] = (file_mode, path.read_bytes())
                continue
            if key not in ('bin/marble-cellular', 'bin/unixnu-wpa_supplicant') and int(ps_m.group(1)) == pagesize:
                continue
            ent = subprocess.run(['codesign', '-d', '--xml', '--entitlements', '-', str(bin_path)],
                                 capture_output=True, check=True).stdout
            if key == 'bin/unixnu-wpa_supplicant':
                component = DEVICE / 'shared/sources/Ath12kWifi'
                subprocess.run([sys.executable, component / 'tools/build-supplicant.py',
                                '--target', 'ios'], check=True)
                shutil.copyfile(component / 'out/wpa-ios/bin/wpa_supplicant', bin_path)
            if key == 'bin/marble-cellular':
                subprocess.run(['xcrun', '--sdk', 'iphoneos', 'clang++', '-std=c++17', '-fobjc-arc',
                                '-target', IOS_TARGET, '-Os', '-framework', 'Foundation',
                                '-framework', 'SystemConfiguration', '-framework', 'CoreTelephony', '-framework', 'Network',
                                DEVICE / 'package/MarbleCellularAgent.mm', '-o', bin_path], check=True)
            cmd = ['codesign', '--force', '--sign', '-', '--pagesize', str(pagesize), '--identifier', id_m.group(1)]
            if ent.strip():
                ent_path = tmp / (Path(key).name + '.entitlements.plist')
                ent_path.write_bytes(ent)
                cmd += ['--entitlements', str(ent_path)]
            cmd.append(str(bin_path))
            subprocess.run(cmd, check=True)
            subprocess.run(['codesign', '--verify', '--strict', str(bin_path)], check=True)
            new_info = subprocess.run(['codesign', '--display', '--verbose=4', str(bin_path)],
                                      capture_output=True, text=True, check=True).stderr
            if not re.search(rf'^Page size={pagesize}$', new_info, re.MULTILINE):
                raise RuntimeError(f'Expected Page size={pagesize} after resigning {key}')
            new_hash_m = re.search(r'^CDHash=([0-9a-f]{40})$', new_info, re.MULTILINE)
            if not new_hash_m:
                raise RuntimeError(f'Missing or invalid CDHash after resigning {key}')
            new_hash = new_hash_m.group(1)
            retired.add(bytes.fromhex(old_hash_m.group(1)))
            added.add(bytes.fromhex(new_hash))
            files[key] = (mode, bin_path.read_bytes())
            print(f'resigned {pagesize}: {key} {old_hash_m.group(1)[:12]} -> {new_hash[:12]}', flush=True)
    return retired, added


FIRMWARE = ('amss.bin', 'board-2.bin', 'm3.bin', 'regdb.bin')


def _signer():
    from marble_native_metal import sign_binary
    return lambda target, identifier: sign_binary(target, identifier, pagesize=PAGE_SIZE)


def trust_module(records):
    """The owner trust module: hash type 2 records sorted by CDHash."""
    body = b''.join(sorted(records))
    return struct.pack('<I16sI', 2, hashlib.sha256(body).digest()[:16], len(records)) + body


def unsigned_macho(data):
    """Whether data is a thin arm64 Mach-O, the form the board builds, with no code signature."""
    if data[:8] != struct.pack('<II', 0xfeedfacf, 0x100000c):
        return False
    count, = struct.unpack_from('<I', data, 16)
    at = 32
    for _ in range(count):
        command, size = struct.unpack_from('<II', data, at)
        if command == 0x1d:  # LC_CODE_SIGNATURE
            return False
        if size < 8:
            raise ValueError('Invalid Mach-O load command')
        at += size
    return True


def write_owner(records, info):
    """Write the owner trust module and record its digest."""
    owner = runtime/'owner.trustcache'
    owner.write_bytes(trust_module(records))
    info['trust_cache_sha256'] = digest(owner)
    save(runtime/'report.json', info)


def trust_records(info, added):
    """Hash type 2 records of every binary this build signed."""
    hashes = {bytes.fromhex(value) for value in (info['power_threads_cdhash'], info['phone_ui_cdhash'],
                                                 info['cdhash'], info['launchd_signature']['cdhash'])}
    if info.get('roothide_hook_cdhash'):
        hashes.add(bytes.fromhex(info['roothide_hook_cdhash']))
    return {value + bytes([2, 0, 0, 0]) for value in hashes | added}


def _apple_auth_cdhash(path):
    detail = subprocess.run(['codesign', '--display', '--verbose=4', str(path)],
                            check=True, capture_output=True, text=True).stderr
    page = re.search(r'^Page size=(\d+)$', detail, re.M)
    if not page or int(page.group(1)) != PAGE_SIZE:
        raise ValueError(f'AppleAuthStore component page size mismatch: {path} (expected {PAGE_SIZE})')
    match = re.search(r'^CDHash=([0-9a-f]{40})$', detail, re.M)
    if not match:
        raise ValueError(f'AppleAuthStore component lacks embedded CDHash: {path}')
    return match.group(1)


def _apple_auth_artifact(folder, name, entry):
    if not isinstance(entry, dict) or 'path' not in entry or 'sha256' not in entry:
        raise ValueError(f'AppleAuthStore manifest entry incomplete: {name}')
    raw = Path(entry['path'])
    if raw.is_absolute():
        raise ValueError(f'AppleAuthStore manifest path must be relative: {name} ({raw})')
    path = (folder / raw).resolve()
    if not path.is_relative_to(folder.resolve()):
        raise ValueError(f'AppleAuthStore manifest path escapes staging folder: {name} ({raw})')
    if not path.is_file():
        raise FileNotFoundError(f'AppleAuthStore artifact missing: {name} ({path})')
    if digest(path) != entry['sha256']:
        raise ValueError(f'AppleAuthStore artifact digest mismatch: {name} ({path})')
    return path


def _apple_auth_components(staging, group, module_name):
    folder = staging / group
    manifest_path = folder / 'manifest.json'
    if manifest_path.is_file():
        manifest = _read_json(manifest_path)
    else:
        import importlib
        try:
            module = importlib.import_module(module_name)
        except ImportError as exc:
            raise RuntimeError(
                f'AppleAuthStore manifest missing ({manifest_path}) and module {module_name} is unavailable'
            ) from exc
        manifest = module.build(folder)
    components = manifest.get('components') if isinstance(manifest, dict) else None
    if not isinstance(components, dict) or not components:
        raise ValueError(f'Invalid AppleAuthStore manifest: {manifest_path}')
    for name, entry in components.items():
        _apple_auth_artifact(folder, name, entry)
    return components


def stage_apple_auth(files, added):
    """Stage the AppleAuthStore components into the addon and trust their CDHashes."""
    staging = Path(os.environ.get(APPLE_AUTH_STAGING_ENV) or APPLE_AUTH_STAGING)
    for group, module_name, mapping, required in APPLE_AUTH_GROUPS:
        components = _apple_auth_components(staging, group, module_name)
        manifest_path = staging / group / 'manifest.json'
        missing = [name for name in required if name not in components]
        if missing:
            raise ValueError(f'AppleAuthStore manifest missing components {missing}: {manifest_path}')
        if len([name for name in ('unixnu-sapd', 'org.unixnu.sapd.plist') if name in components]) == 1:
            raise ValueError(f'AppleAuthStore sapd binary and plist must be staged together: {manifest_path}')
        for name, entry in sorted(components.items()):
            if name not in mapping:
                raise ValueError(f'Unexpected AppleAuthStore component {name}: {manifest_path}')
            path = _apple_auth_artifact(staging / group, name, entry)
            key = mapping[name]
            if key in APPLE_AUTH_MACHO:
                cdhash = entry.get('cdhash')
                if not isinstance(cdhash, str) or len(cdhash) != 40:
                    raise ValueError(f'AppleAuthStore component lacks a CDHash: {name}')
                actual_cdhash = _apple_auth_cdhash(path)
                if actual_cdhash != cdhash:
                    raise ValueError(f'AppleAuthStore CDHash mismatch for {name}: manifest {cdhash} != binary {actual_cdhash}')
                added.add(bytes.fromhex(actual_cdhash))
            files[key] = (0o644 if key.endswith('.plist') else 0o755, path.read_bytes())


def require_runtime_files(files, bluetooth=False):
    """Check the board services that the packed runtime must carry."""
    required = {
        'bin/marble-cellular', 'bin/unixnu-wpa_supplicant',
        'daemons/org.unixnu.wifi.supplicant.plist',
        'appleauth-lib/libunixnu_apple_auth_store.dylib',
        'appleauth-lib/libunixnu-ldid.dylib',
        'bin/unixnu-anisetted', 'bin/unixnu-nacd',
        'daemons/org.unixnu.anisetted.plist', 'daemons/org.unixnu.nacd.plist',
        'wired-hal/MarbleHaptics.driver/MarbleHaptics',
        'wp-local/DefaultWallpapers~iphone.plist',
    }
    # sapd is an optional fallback; require it only when either half was staged.
    if {'bin/unixnu-sapd', 'daemons/org.unixnu.sapd.plist'} & files.keys():
        required.update(('bin/unixnu-sapd', 'daemons/org.unixnu.sapd.plist'))
    if bluetooth:
        required.update(('bluetooth-lib/QcaBTType0.dylib', 'bluetooth-bin/BlueTool',
                         'bluetooth-bin/bluetoothd', 'bluetooth-bin/QcaBluetooth.runtime'))
        plugin = 'wired-hal/BTAudioHALPlugin.driver/'
        required.add(plugin + 'Info.plist')
        if plugin + 'Info.plist' in files:
            required.add(plugin + plistlib.loads(files[plugin + 'Info.plist'][1])['CFBundleExecutable'])
    required.update('firmware/ath11k/WCN6855/hw2.1/' + name for name in FIRMWARE)
    required.add(video.PREFIX + '/vpu20_4v.mbn')
    if required - files.keys():
        raise ValueError(f'Missing board services: {sorted(required - files.keys())}')


def stock_hal(files, bluetooth=False):
    """Carry the OS audio HAL plug-ins in the wired-hal overlay."""
    hal = system/'System/Library/Audio/Plug-Ins/HAL'
    if not hal.is_dir():
        raise FileNotFoundError(hal)
    for path in hal.rglob('*'):
        if path.is_file() and (bluetooth or path.relative_to(hal).parts[0] != 'BTAudioHALPlugin.driver'):
            files['wired-hal/'+str(path.relative_to(hal))] = (path.stat().st_mode & 0o777, path.read_bytes())


def native_metal_bundle(files, compiler, sign):
    """Build the NativeMetal bundle into `files` and return its build identity."""
    from build_phone_ui import build_phone_ui_dylib
    from build_root_hide_hook import build_roothide_hook_dylib
    from marble_native_metal import NM_REPO, build_plugin
    bundle = 'addons/NativeAdrenoMetal.bundle/'
    nm_bundle = build_plugin(BUILD/'metal')
    for key in list(files):
        if key.startswith(bundle):
            rel = key[len(bundle):]
            if rel == 'Info.plist' or rel == 'air-cache.nmpack' or (rel.startswith('Marble') and rel.endswith('.dylib')):
                dst = nm_bundle/rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(files[key][1])
                dst.chmod(files[key][0])
            files.pop(key)
    seed = runtime/'air-cache-system.nmpack'
    seed_report = _read_json(seed.with_suffix('.json'))
    if (seed_report.get('native_msaa') is not False or seed_report['build'] != SYSTEM['build']
            or seed_report.get('volume_uuid') != SYSTEM['images']['OS']['volume_uuid']
            or digest(seed) != seed_report['sha256'] or
            seed_report['compiler'] != digest(compiler)):
        raise ValueError('System shader cache mismatch')
    shutil.copyfile(seed, nm_bundle/'air-cache.nmpack')
    sdk = subprocess.check_output(['xcrun','--sdk','iphoneos','--show-sdk-path'],text=True).strip()
    ui_hash = sign(build_phone_ui_dylib(runtime, nm_bundle, sdk), 'org.unixnu.marble.phone-ui')
    hook_hash = sign(build_roothide_hook_dylib(runtime, nm_bundle, sdk),
                     'org.unixnu.marble.roothide-hook')
    subprocess.run(['xcrun', 'install_name_tool', '-change',
                    '/System/Library/Frameworks/Foundation.framework/Foundation',
                    '@loader_path/MarblePhoneUI.dylib', nm_bundle/'NativeAdrenoMetal'], check=True)
    exe = nm_bundle/'MarblePowerThreads.dylib'
    subprocess.run(['xcrun','--sdk','iphoneos','clang','-target',IOS_TARGET,
                    '-dynamiclib','-Os','-Wall','-Werror','-install_name','@rpath/'+exe.name,
                    DEVICE/'package/runtime/MarblePowerThreads.c','-o',exe],check=True)
    identity = sign(exe, 'org.unixnu.marble.power-threads')
    nm_rev = subprocess.check_output(['git', '-C', NM_REPO, 'rev-parse', '--short', 'HEAD'], text=True).strip()
    record = {'build': SYSTEM['build'], 'driver': 'NativeAdrenoMetalV2',
              'native_metal_commit': nm_rev, 'abi': 'submit-manifest', 'zero_vulkan': True,
              'phone_ui_cdhash': ui_hash, 'roothide_hook_cdhash': hook_hash}
    save(nm_bundle/'gpu-build.json', record)
    nm_cdhash = sign(nm_bundle, 'org.blu-sharky.NativeAdrenoMetal')
    for path in sorted(nm_bundle.rglob('*')):
        if path.is_file():
            rel = path.relative_to(nm_bundle).as_posix()
            mode = 0o755 if (rel == 'NativeAdrenoMetal' or rel.endswith('.dylib')) else 0o644
            files[bundle + rel] = (mode, path.read_bytes())
    files['addons/NativeAdrenoMetal.publish'] = (0o644, b'1\n')
    return {'seed_sha256': digest(nm_bundle/'air-cache.nmpack'), 'cdhash': nm_cdhash,
            'phone_ui_cdhash': ui_hash, 'roothide_hook_cdhash': hook_hash,
            'power_threads_cdhash': identity, 'native_metal_commit': nm_rev}


def launchd_cache(files, info, bluetooth, added, bt_overrides=None):
    """Merge the board services into the OS launchd cache and sign it."""
    cache = configure_jobs(files['xpc/launchd.plist'][1], bluetooth)
    if bluetooth and bt_overrides:
        for label, overrides in bt_overrides.items():
            key = f'/System/Library/LaunchDaemons/{label}.plist'
            if key not in cache['LaunchDaemons']:
                raise ValueError(f'Missing Bluetooth launchd job for override: {label}')
            cache['LaunchDaemons'][key].update(overrides)
    from marble_ssh import install_ssh
    install_ssh(files, cache, added)
    for key in sorted(files):
        if not (key.startswith('daemons/org.unixnu.') and key.endswith('.plist')):
            continue
        target = '/System/Library/LaunchDaemons/' + Path(key).name
        if target in cache['LaunchDaemons']:
            continue
        job = plistlib.loads(files[key][1])
        if job.get('Label') != Path(key).stem:
            raise ValueError(f'Unexpected launchd label in {key}')
        cache['LaunchDaemons'][target] = job
    info['poster_providers'] = register_posters(cache, files)
    path = runtime/'launchd.plist'
    path.write_bytes(plistlib.dumps(cache,sort_keys=False))
    subprocess.run(['plutil','-convert','binary1',path],check=True)
    assert plistlib.loads(path.read_bytes()) == cache
    files['xpc/'+path.name] = (0o644, path.read_bytes())
    boot = runpy.run_path(str(boot_runtime_script()))
    sig_path = path.with_suffix('.plist.sig')
    subprocess.run(['codesign', '--force', '--sign', '-', '--pagesize', str(PAGE_SIZE),
                    '--digest-algorithm', 'sha256', '--identifier', 'org.unixnu.wifi.launchd-cache',
                    '--detached', sig_path, path], check=True)
    files['xpc/'+sig_path.name] = (0o644, sig_path.read_bytes())
    return {'cdhash': boot['verified_cdhash'](path, sig_path),
            'detached_signature_sha256': digest(sig_path),
            'disabled_jobs': sorted(DISABLED_JOBS)}


def runtime_finish(files, info, compiler, bluetooth, added, bt_overrides=None):
    """Build the board payload and report that both runtime producers share."""
    from marble_native_metal import pack_addon
    info.update(native_metal_bundle(files, compiler, _signer()))
    sig = launchd_cache(files, info, bluetooth, added, bt_overrides)
    for section in (info, info['cellular']):
        section['launchd'].update(output_sha256=digest(runtime/'launchd.plist'),
                                  removed_jobs=sorted(ANALYSIS_JOBS - bt.JOBS if bluetooth
                                                      else ANALYSIS_JOBS | {'com.apple.BlueTool'}),
                                  original_entries_preserved=False)
    info['cellular']['signature'] = info['launchd_signature'] = sig
    if unsigned := [key for key, (mode, data) in sorted(files.items()) if unsigned_macho(data)]:
        raise ValueError(f'Unsigned board binaries: {unsigned}')
    info.pop('ui_flags', None)
    info.update(files=len(files), page_size=PAGE_SIZE, bluetooth=bluetooth)
    addon = runtime/'runtime.gpuaddon'
    pack_addon([(key,*value) for key,value in sorted(files.items())],addon)
    addon_bytes = addon.stat().st_size
    if not 24 <= addon_bytes <= 128 << 20:
        raise ValueError(f'Runtime addon size {addon_bytes} exceeds 128 MiB loader capacity')
    info['addon_sha256'] = digest(addon)
    return addon


def runtime_build(compiler, bluetooth=False):
    """Transform the installed runtime set into the board's runtime set."""
    from prepare_phone_resources import unpack_addon
    runtime.mkdir(parents=True, exist_ok=True)
    files = unpack_addon(base/'runtime.gpuaddon')
    bt.remove_audio_plugin(files)
    # A device dump must replace the whole WCN6855 set together, including the M16T BDF.
    wifi_root = Path('firmware/ath11k/WCN6855/hw2.1')
    if (INPUTS / wifi_root).is_dir():
        for name in FIRMWARE:
            key = str(wifi_root / name)
            blob = (INPUTS / key).read_bytes()
            if not blob:
                raise ValueError(f'Empty Wi-Fi firmware file: {key}')
            files[key] = (files[key][0], blob)
    video.stage(files)
    model = KERNEL['ui_identity']['target_type']
    for resource in (f'System/Library/EventTimingProfiles/{model}.Default.plist',
                     f'System/Library/EventTimingProfiles/{model}.Touch.plist',
                     f'Library/Audio/Tunings/{model}/Haptics/hapticengineconfig.plist'):
        if not (system/resource).is_file():
            raise FileNotFoundError(system/resource)
    # Keep the hardware HAL, use stock timing and audio tuning on the system volume.
    for key in list(files):
        if key.startswith(('event-timing/', 'haptics-tunings/')):
            del files[key]
    info = _read_json(base / 'report.json')
    resigned_retired, resigned_added = resign_addon_binaries(files, info, PAGE_SIZE)
    bt_overrides = None
    if bluetooth:
        bt_overrides = bt.stage_userland(files, resigned_added, BUILD / 'bluetooth-userland', system / 'usr/sbin/bluetoothd')
        bt.stage(files)
    install_wallpapers(files, info)
    for key in list(files):
        if key.startswith('haptics-hal/'):
            entry = files.pop(key)
            if key.startswith('haptics-hal/MarbleHaptics.driver/'):
                files[key.replace('haptics-hal/', 'wired-hal/')] = entry
    stock_hal(files, bluetooth)
    stage_apple_auth(files, resigned_added)
    require_runtime_files(files, bluetooth)
    owner_retired = {bytes.fromhex(info['launchd_signature']['cdhash']),
                     bytes.fromhex(info['phone_ui_cdhash']),
                     bytes.fromhex(info['cdhash'])}
    if info.get('roothide_hook_cdhash'):
        owner_retired.add(bytes.fromhex(info['roothide_hook_cdhash']))
    retired = owner_retired | resigned_retired
    runtime_finish(files, info, compiler, bluetooth, resigned_added, bt_overrides)
    tc = base/'owner.trustcache'
    records = {r[0] for r in struct.iter_unpack('24s',tc.read_bytes()[24:])}
    present = {row[:20] for row in records}
    # Stock Apple extensions (e.g. 4 KiB-signed posters-local/*.appex) live in Apple's trustcache,
    # not base/owner.trustcache; require only the owner-signed report identities to be present.
    assert owner_retired <= present, f'Retired CDHashes missing from trustcache: {len(owner_retired - present)}'
    records = {row for row in records if row[:20] not in retired}
    write_owner(records | trust_records(info, resigned_added), info)


def pinned_firmware():
    """The WCN6855 firmware set pinned by profiles/wifi-wcn6855-hw21.json."""
    root = Path('firmware/ath11k/WCN6855/hw2.1')
    spec = _read_json(DEVICE / 'profiles/wifi-wcn6855-hw21.json')
    files = {}
    for item in spec['files']:
        if item['name'] not in FIRMWARE:
            continue
        data = (INPUTS / root / item['name']).read_bytes()
        if len(data) != item['bytes'] or hashlib.sha256(data).hexdigest() != item['sha256']:
            raise ValueError(f'Wi-Fi firmware differs from its pinned input: {item["name"]}')
        files[str(root / item['name'])] = (0o644, data)
    return files


def board_services(files, added):
    """Build and ad-hoc sign the board's own services, then stage their launchd jobs."""
    sign = _signer()
    with tempfile.TemporaryDirectory(dir=runtime) as temporary:
        out = Path(temporary)
        agent = build_agent(out)
        added.add(bytes.fromhex(sign(agent, CELLULAR)))
        files['bin/marble-cellular'] = (0o755, agent.read_bytes())
        added.add(bytes.fromhex(sign_supplicant(build_supplicant(DEVICE/'shared/sources/Ath12kWifi', out))))
        for key in ('bin/unixnu-wpa_supplicant', 'etc/wifi/wpa_supplicant.conf',
                    'daemons/org.unixnu.wifi.supplicant.plist'):
            files[key] = (0o755 if key.startswith('bin/') else 0o644, (out/key).read_bytes())
        sdk = subprocess.check_output(['xcrun','--sdk','iphoneos','--show-sdk-path'],text=True).strip()
        mac = subprocess.check_output(['xcrun','--sdk','macosx','--show-sdk-path'],text=True).strip()
        hal = out/'hal'
        hal.mkdir()
        added.add(bytes.fromhex(build_driver(hal, Path(sdk), Path(mac))))
        for path in sorted(hal.rglob('*')):
            if path.is_file():
                mode = 0o755 if path.name == 'MarbleHaptics' else 0o644
                files['wired-hal/' + path.relative_to(hal).as_posix()] = (mode, path.read_bytes())
    jobs = {f'/System/Library/LaunchDaemons/{Path(key).name}': plistlib.loads(data)
            for key, (mode, data) in files.items() if key.startswith('daemons/')}
    jobs['/System/Library/LaunchDaemons/org.unixnu.marble.cellular.plist'] = cellular_job()
    files['xpc/launchd.plist'] = (0o644, plistlib.dumps({'LaunchDaemons': jobs}))


def runtime_source(compiler, bluetooth=False):
    """Build the first runtime set for the installed system from the board sources.

    runtime_build transforms an installed set; this produces the set it starts
    from. Only board binaries are ad-hoc signed; Apple's files keep their own signatures.
    """
    runtime.mkdir(parents=True, exist_ok=True)
    files = {}
    info = {'build': SYSTEM['build'], 'abi': 'submit-manifest',
            'launchd': {}, 'cellular': {'launchd': {}},
            # The HAL is compiled with -DMARBLE_CELLULAR=1 and the agent is packed.
            'cellular_voice': True}
    added = set()
    board_services(files, added)
    bt_overrides = None
    if bluetooth:
        bt_overrides = bt.stage_userland(files, added, BUILD / 'bluetooth-userland', system / 'usr/sbin/bluetoothd')
        bt.stage(files)
    files.update(pinned_firmware())
    video.stage(files)
    install_wallpapers(files, info)
    stock_hal(files, bluetooth)
    stage_apple_auth(files, added)
    require_runtime_files(files, bluetooth)
    runtime_finish(files, info, compiler, bluetooth, added, bt_overrides)
    write_owner(trust_records(info, added), info)


def build_first_runtime(bluetooth=False):
    """Produce the first runtime set from the board sources."""
    from marble_native_metal import build_air_precompiler
    from prepare_shaders import prepare
    compiler = build_air_precompiler(BUILD/'metal-host')
    prepare(runtime, compiler)
    runtime_source(compiler, bluetooth)

def pack(bluetooth=False):
    from pack_device import pack as assemble
    assemble(work / 'kernel.release.macho', runtime, OUTPUT, bluetooth=bluetooth)


def build(bluetooth=False):
    from prepare_shaders import prepare
    runtime.mkdir(parents=True, exist_ok=True)
    from marble_native_metal import build_air_precompiler
    compiler = build_air_precompiler(BUILD/'metal-host')
    prepare(runtime, compiler)
    kernel_build(bluetooth)
    runtime_build(compiler, bluetooth)
    pack(bluetooth)


if __name__ == '__main__':
    build()
