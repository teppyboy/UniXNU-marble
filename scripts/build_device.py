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
from build_marble_haptics import compile_driver
from cellular import build_agent
from cellular import job as cellular_job
from marble_wifi_userspace import build as build_supplicant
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
    boot = INPUTS / 'kernel/libMarbleBoot.a'
    target = work / 'libMarbleBoot.a'
    if boot.is_file():
        shutil.copy2(boot, target)
    else:
        target.unlink(missing_ok=True)
    for src in (INPUTS/'kernel').glob('lib*.a'):
        if src.name == 'libMarbleBoot.a':
            continue
        dst = work / src.name
        if not dst.is_file() or src.stat().st_mtime_ns > dst.stat().st_mtime_ns:
            shutil.copy2(src, dst)

def poster_provider_table():
    cache = stock_launchd()
    register_posters(cache, None)
    directory = '/System/Library/ExtensionKit/Extensions/'
    records = []
    for bundle, entry in sorted(cache['AppExtensions'].items()):
        info = entry['_infoPlist']
        point = info.get('EXAppExtensionAttributes', {}).get('EXExtensionPointIdentifier')
        if point != 'com.apple.posterkit.provider' or not bundle.startswith(directory):
            continue
        executable = entry['_executablePath']
        if executable != bundle + '/' + info['CFBundleExecutable']:
            raise ValueError(f'Unexpected poster executable: {executable}')
        records.append('    {' + json.dumps(info['CFBundleIdentifier']) + ', ' + json.dumps(executable) + '},')
    (work / 'MarblePosterProviders.inc').write_text('\n'.join(records) + '\n')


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


def kernel_build(bluetooth=False):
    work.mkdir(parents=True, exist_ok=True)
    # Never reuse development controller objects in a subsequent default build.
    _seed_archives()
    board.generate(work)
    from marble_board_sources import prepare_board_sources
    prepare_board_sources(work)
    vendor_bin = SDK / 'sensor-work/registry/vendor.bin'
    vendor_inc = work / 'MarbleVendorData.inc'
    if not vendor_inc.is_file() or vendor_bin.stat().st_mtime_ns > vendor_inc.stat().st_mtime_ns:
        data = vendor_bin.read_bytes()
        lines = [f'static const uint8_t vendorBytes[{len(data)}] = {{']
        for i in range(0, len(data), 16):
            lines.append('    ' + ','.join(f'0x{b:02x}' for b in data[i:i+16]) + ',')
        lines.append('};')
        vendor_inc.write_text('\n'.join(lines) + '\n')
    poster_provider_table()
    units: list[tuple[Path | None, Path]] = list(board.board_sources())
    if bluetooth:
        units.extend(bt.kernel_units(board.BOOT))
    units.extend((board.BOOT / (Path(name).stem + '.command.json'), board.PKG / name)
                 for name in ('runtime/MarbleExecutableDirectory27.c', 'runtime/MarbleImage4Monitor27.c',
                              'runtime/MarbleTrustQuery27.c', 'runtime/MarbleVfsPolicy27.c',
                              'MarbleSurfaceClock.c'))
    voice_dir = os.environ.get('MARBLE_VOICE_DIR', WORKSPACE / 'cache/marble-voice-local/packs')
    extra_units, cellular, audio_mod, abi_mod = board.prepare_cellular(work, voice_dir)
    units.extend(extra_units)
    board.check_units(units)
    with ThreadPoolExecutor(max_workers=8) as pool:
        objects = list(pool.map(lambda u: board.compile_unit(u, cellular, incremental=True, bluetooth=bluetooth), units))
    functions, data = audio_mod.bindings(work, work / 'MarbleCodecDevice.o', cellular[1])
    for source in abi_mod.emit_bindings({**functions, **data}, work, 'ioa2'):
        obj = source.with_suffix('.o')
        abi_mod.assemble(source, obj)
        objects.append(obj)
    objects.extend(stock_bindings(abi_mod, 'marble-boot'))
    board.archive_replace(work / 'libMarbleBoot.a', objects)
    storage_units = [(board.STORAGE / (s + '.command.json'), board.PKG / (s + '.cpp'))
                     for s in ('MarbleRootDisk', 'MarbleUfs')]
    storage_units.append((board.STORAGE / 'IOBlockStorageDevice.command.json',
                          SDK / 'marble-storage/generated/IOBlockStorageDevice.cpp'))
    board.check_units(storage_units)
    with ThreadPoolExecutor(max_workers=8) as pool:
        storage_objs = list(pool.map(lambda u: board.compile_unit(u, cellular, incremental=True), storage_units))
    board.archive_replace(work / 'libMarbleStorage.a', storage_objs)
    gpu_sources = board.gpu_sources(board.PKG, board.SRC, board.SRC, work / 'NativeAdrenoAccelerator.cpp')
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
    core_archive = XNU_16K_DIR / 'obj/RELEASE_ARM64_BCM2837/mach.release.bcm2837.link/mach.release.bcm2837.a'
    from marble_necp import network_core
    core_archive = network_core(core_archive)
    k.link(('marble-gpu','marble-boot','marble-storage','armcpu','armdt-platform'), core_archive)
    native = work/'kernel.native.macho'
    old = KERNEL['kernel']['linked_systemos_volume_uuid'].encode()
    new = SYSTEM['images']['Cryptex1,SystemOS']['volume_uuid'].encode()
    raw = native.read_bytes()
    if old != new:
        if raw.count(old) != 1:
            raise ValueError('Kernel SystemOS volume reference must be unique')
        native.write_bytes(raw.replace(old, new))
    fileset = work/'kernel.fileset.macho'
    subprocess.run([sys.executable,DEVICE/'scripts/prelink.py','--native',native,'--work',work/'prelink','--out',fileset],check=True)
    finish_kernel(fileset)

def finish_kernel(fileset):
    import patch_swap_end as swap
    sys.path.insert(0, str(DEVICE / 'shared/sources/XnuPrelink'))
    from kc_image import Image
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


def configure_jobs(data, bluetooth=False):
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
        for label in bt.JOBS | {'com.apple.BlueTool'}:
            if sum(job.get('Label') == label for job in jobs.values()) != 1:
                raise ValueError(f'Expected one Bluetooth service: {label}')
    for label in sorted(ANALYSIS_JOBS - bt.JOBS if bluetooth else ANALYSIS_JOBS):
        key = '/System/Library/LaunchDaemons/' + label + '.plist'
        if jobs.pop(key)['Label'] != label:
            raise ValueError(key)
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
    keep_hal = 'haptics-hal/MarbleHaptics.driver/MarbleHaptics'
    bundle_prefix = 'addons/NativeAdrenoMetal.bundle/'
    rebuilt_skip = {
        bundle_prefix + 'NativeAdrenoMetal',
        bundle_prefix + 'MarblePhoneUI.dylib',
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
            if key.startswith(('haptics-hal/', 'wired-hal/')) and key != keep_hal:
                continue
            mode, data = files[key]
            if len(data) < 4 or data[:4] not in (b'\xcf\xfa\xed\xfe', b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca'):
                continue
            bin_path = tmp / Path(key).name
            bin_path.write_bytes(data)
            bin_path.chmod(mode or 0o755)
            old_info = subprocess.run(['codesign', '--display', '--verbose=4', str(bin_path)],
                                      capture_output=True, text=True, check=True).stderr
            old_hash_m = re.search(r'^CDHash=([0-9a-f]{40})$', old_info, re.MULTILINE)
            id_m = re.search(r'^Identifier=(.+)$', old_info, re.MULTILINE)
            ps_m = re.search(r'^Page size=(\d+)$', old_info, re.MULTILINE)
            if not old_hash_m or not id_m or not ps_m:
                raise RuntimeError(f'Missing codesign metadata for {key}:\n{old_info}')
            if key == keep_hal:
                from build_marble_haptics import build_driver
                def sdk_path(name):
                    return Path(subprocess.check_output(
                        ['xcrun', '--sdk', name, '--show-sdk-path'], text=True).strip())
                cdhash = build_driver(tmp, sdk_path('iphoneos'), sdk_path('macosx'))
                retired.add(bytes.fromhex(old_hash_m.group(1)))
                added.add(bytes.fromhex(cdhash))
                files[key] = (mode, (tmp / 'MarbleHaptics.driver/MarbleHaptics').read_bytes())
                continue
            if int(ps_m.group(1)) == pagesize:
                continue
            ent = subprocess.run(['codesign', '-d', '--xml', '--entitlements', '-', str(bin_path)],
                                 capture_output=True, check=True).stdout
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


def _no_signature(target, identifier):
    """Signer of an unsigned build: the CDHash stays unknown."""
    return None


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


def signing_required(files):
    """The board binaries that still need an ad-hoc signature. Apple's signed files keep theirs."""
    required = [key for key, (mode, data) in sorted(files.items()) if unsigned_macho(data)]
    if 'xpc/launchd.plist' in files:
        required.append('xpc/launchd.plist.sig')
    return required


def require_runtime_files(files, bluetooth=False):
    """Check the board services that the packed runtime must carry."""
    required = {
        'bin/marble-cellular', 'bin/unixnu-wpa_supplicant',
        'daemons/org.unixnu.wifi.supplicant.plist',
        'wired-hal/MarbleHaptics.driver/MarbleHaptics',
        'wp-local/DefaultWallpapers~iphone.plist',
    }
    if bluetooth:
        plugin = 'wired-hal/BTAudioHALPlugin.driver/'
        required.add(plugin + 'Info.plist')
        if plugin + 'Info.plist' in files:
            required.add(plugin + plistlib.loads(files[plugin + 'Info.plist'][1])['CFBundleExecutable'])
    required.update('firmware/ath11k/WCN6855/hw2.1/' + name for name in FIRMWARE)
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
    from marble_native_metal import NM_REPO, build_plugin
    # The first runtime set stays unsigned: no CDHash is recorded.
    sign = sign or _no_signature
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
              'native_metal_commit': nm_rev, 'abi': 'submit-manifest', 'zero_vulkan': True}
    if ui_hash:
        record['phone_ui_cdhash'] = ui_hash
    save(nm_bundle/'gpu-build.json', record)
    nm_cdhash = sign(nm_bundle, 'org.blu-sharky.NativeAdrenoMetal')
    for path in sorted(nm_bundle.rglob('*')):
        if path.is_file():
            rel = path.relative_to(nm_bundle).as_posix()
            mode = 0o755 if (rel == 'NativeAdrenoMetal' or rel.endswith('.dylib')) else 0o644
            files[bundle + rel] = (mode, path.read_bytes())
    return {'seed_sha256': digest(nm_bundle/'air-cache.nmpack'), 'cdhash': nm_cdhash,
            'phone_ui_cdhash': ui_hash, 'power_threads_cdhash': identity,
            'native_metal_commit': nm_rev}


def launchd_cache(files, info, bluetooth, sign, added):
    """Merge the board services into the OS launchd cache and sign it."""
    cache = configure_jobs(files['xpc/launchd.plist'][1], bluetooth)
    if sign:
        from marble_ssh import install_ssh
        install_ssh(files, cache, added)
    info['poster_providers'] = register_posters(cache, files)
    path = runtime/'launchd.plist'
    path.write_bytes(plistlib.dumps(cache,sort_keys=False))
    subprocess.run(['plutil','-convert','binary1',path],check=True)
    assert plistlib.loads(path.read_bytes()) == cache
    files['xpc/'+path.name] = (0o644, path.read_bytes())
    if not sign:
        return None
    boot = runpy.run_path(str(boot_runtime_script()))
    sig_path = path.with_suffix('.plist.sig')
    subprocess.run(['codesign', '--force', '--sign', '-', '--pagesize', str(PAGE_SIZE),
                    '--digest-algorithm', 'sha256', '--identifier', 'org.unixnu.wifi.launchd-cache',
                    '--detached', sig_path, path], check=True)
    files['xpc/'+sig_path.name] = (0o644, sig_path.read_bytes())
    return {'cdhash': boot['verified_cdhash'](path, sig_path),
            'detached_signature_sha256': digest(sig_path)}


def runtime_finish(files, info, compiler, bluetooth, sign, added):
    """Build the board payload and report that both runtime producers share."""
    from marble_native_metal import pack_addon
    gpu = native_metal_bundle(files, compiler, sign)
    info.update(seed_sha256=gpu['seed_sha256'], native_metal_commit=gpu['native_metal_commit'])
    if gpu['cdhash']:
        info.update(cdhash=gpu['cdhash'], phone_ui_cdhash=gpu['phone_ui_cdhash'],
                    power_threads_cdhash=gpu['power_threads_cdhash'])
    sig = launchd_cache(files, info, bluetooth, sign, added)
    for section in (info, info['cellular']):
        section['launchd'].update(output_sha256=digest(runtime/'launchd.plist'),
                                  removed_jobs=sorted(ANALYSIS_JOBS - bt.JOBS if bluetooth else ANALYSIS_JOBS),
                                  original_entries_preserved=False)
    if sig:
        info['cellular']['signature'] = info['launchd_signature'] = sig
    info.pop('ui_flags', None)
    info.update(files=len(files), page_size=PAGE_SIZE, bluetooth=bluetooth)
    addon = runtime/'runtime.gpuaddon'
    pack_addon([(key,*value) for key,value in sorted(files.items())],addon)
    info['addon_sha256'] = digest(addon)
    return addon


def runtime_build(compiler, bluetooth=False):
    """Transform the installed runtime set into the board's runtime set."""
    from prepare_phone_resources import unpack_addon
    runtime.mkdir(parents=True, exist_ok=True)
    files = unpack_addon(base/'runtime.gpuaddon')
    bt.remove_audio_plugin(files)
    if bluetooth:
        bt.stage(files)
    # A device dump must replace the whole WCN6855 set together, including the M16T BDF.
    wifi_root = Path('firmware/ath11k/WCN6855/hw2.1')
    if (INPUTS / wifi_root).is_dir():
        for name in FIRMWARE:
            key = str(wifi_root / name)
            blob = (INPUTS / key).read_bytes()
            if not blob:
                raise ValueError(f'Empty Wi-Fi firmware file: {key}')
            files[key] = (files[key][0], blob)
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
    install_wallpapers(files, info)
    for key in list(files):
        if key.startswith('haptics-hal/'):
            entry = files.pop(key)
            if key.startswith('haptics-hal/MarbleHaptics.driver/'):
                files[key.replace('haptics-hal/', 'wired-hal/')] = entry
    stock_hal(files, bluetooth)
    require_runtime_files(files, bluetooth)
    retired = {bytes.fromhex(info['launchd_signature']['cdhash']),
               bytes.fromhex(info['phone_ui_cdhash']),
               bytes.fromhex(info['cdhash'])} | resigned_retired
    runtime_finish(files, info, compiler, bluetooth, _signer(), resigned_added)
    owner = runtime/'owner.trustcache'
    tc = base/'owner.trustcache'
    records = {r[0] for r in struct.iter_unpack('24s',tc.read_bytes()[24:])}
    assert retired <= {row[:20] for row in records}, f'Retired CDHashes missing from trustcache: {len(retired - {row[:20] for row in records})}'
    records = {row for row in records if row[:20] not in retired}
    for h in resigned_added:
        records.add(h + bytes([2,0,0,0]))
    for h in (info['power_threads_cdhash'], info['phone_ui_cdhash'], info['cdhash'], info['launchd_signature']['cdhash']):
        records.add(bytes.fromhex(h)+bytes([2,0,0,0]))
    owner.write_bytes(trust_module(records))
    info['trust_cache_sha256'] = digest(owner)
    save(runtime/'report.json', info)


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


def board_services(files):
    """Build the board's own runtime services and stage their launchd jobs."""
    with tempfile.TemporaryDirectory(dir=runtime) as temporary:
        out = Path(temporary)
        files['bin/marble-cellular'] = (0o755, build_agent(out).read_bytes())
        build_supplicant(DEVICE/'shared/sources/Ath12kWifi', out)
        for key in ('bin/unixnu-wpa_supplicant', 'etc/wifi/wpa_supplicant.conf',
                    'daemons/org.unixnu.wifi.supplicant.plist'):
            files[key] = (0o755 if key.startswith('bin/') else 0o644, (out/key).read_bytes())
        sdk = subprocess.check_output(['xcrun','--sdk','iphoneos','--show-sdk-path'],text=True).strip()
        mac = subprocess.check_output(['xcrun','--sdk','macosx','--show-sdk-path'],text=True).strip()
        hal = out/'hal'
        hal.mkdir()
        bundle = compile_driver(hal, Path(sdk), Path(mac)).parent
        for path in sorted(bundle.rglob('*')):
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
    from. The binaries stay unsigned: report.json lists them under
    signing_required and no owner.trustcache is written until they are signed.
    """
    runtime.mkdir(parents=True, exist_ok=True)
    files = {}
    info = {'build': SYSTEM['build'], 'abi': 'submit-manifest',
            'launchd': {}, 'cellular': {'launchd': {}},
            # The HAL is compiled with -DMARBLE_CELLULAR=1 and the agent is packed.
            'cellular_voice': True}
    board_services(files)
    if bluetooth:
        bt.stage(files)
    files.update(pinned_firmware())
    install_wallpapers(files, info)
    stock_hal(files, bluetooth)
    require_runtime_files(files, bluetooth)
    runtime_finish(files, info, compiler, bluetooth, None, set())
    info['signing_required'] = signing_required(files)
    save(runtime/'report.json', info)


def build_first_runtime(bluetooth=False):
    """Produce the unsigned first runtime set from the board sources."""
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
