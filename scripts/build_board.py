"""Build the marble board sources with the kernel SDK and ABI bindings."""
import json
import subprocess
from pathlib import Path

import kernel_toolchain as k
import marble_gpu_sources
import marble_panel_commands
from target import BUILD, DEVICE, SYSTEM
from target import SDK as ROOT

gpu_sources = marble_gpu_sources.gpu_sources
generate = marble_panel_commands.generate

OUT = BUILD/'kernel'
PKG = DEVICE/'package'
SRC = DEVICE/'shared/sources'
IRIS = SRC/'QcomIris'
LINUX = IRIS/'deps/linux/drivers/media/platform/qcom/iris'
BOOT = ROOT/'marble-boot/obj'
STORAGE = ROOT/'marble-storage/obj'
LATE = {'MarbleBattery', 'MarbleBootWatchdog', 'MarbleUsb', 'NativeHomeInput',
        'MarbleWifiNet', 'NativeAES', 'NativeKeyStoreEvents', 'MarbleRootDisk',
        'IOBlockStorageDevice', 'VtParavirt', 'coachz_baseband', 'MarbleCodecDevice'}
INCLUDES = [PKG/'MarblePkg/Include', SRC/'ArmSmmu4K', SRC/'Ath12kWifi/include',
            SRC/'QcomGeniSpi', IRIS/'include', IRIS/'shim', IRIS/'kernel', LINUX]


def check_units(units):
    seen = set()
    for record, override in units:
        source, obj = k.unit_paths(k.read_record(record) if override is None else None, override)
        key = obj.name.casefold()
        if key in seen:
            raise ValueError(f'Duplicate kernel output: {source.stem}')
        seen.add(key)


def board_sources():
    for record in sorted(BOOT.glob('*.command.json')):
        try:
            recipe = json.loads(record.read_text().strip().removesuffix(','))
            old = Path(recipe.get('file') or recipe['source'])
        except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
            raise ValueError(f'Invalid boot record: {record}') from exc
        if old.stem in ('ArmCpu', 'ArmDTPlatform'):
            continue
        group = old.parent.name
        source = PKG/old.name
        if group == 'generated':
            source = OUT/old.name
        elif group == 'audio':
            source = PKG/group/old.name
        elif group not in ('marble', 'package'):
            source = SRC/group/old.name
        if old.stem == 'NativeLegacyDisplayHelpers':
            source = PKG/old.name
            yield k.unit_record(record, source.stem), source
            continue
        if old.stem == 'MarbleCpuPowerProfile':
            source = PKG/'MarbleCpuSleep.c'
        if old.stem.startswith(('MarbleBluetooth', 'qbt_', 'btqca')):
            continue
        if old.stem == 'MarbleUiPolicy27':
            source = PKG/'runtime/MarbleUiPolicy27.c'
        elif group.endswith(('-runtime', '-display', '-ioav')) or old.stem in ('MarbleSurfaceClock', 'MarbleSystemOS', 'MarbleUiPolicy'):
            continue
        yield k.unit_record(record, source.stem), source
    for name in ('MarblePerfHud.cpp', 'MarbleSsc.c', 'MarbleVideoCc.c', 'MarbleAppsSmmu.c', 'MarbleVideoFirmware.c',
                 'MarbleVideo.cpp', 'MarbleVideoToolbox.cpp'):
        yield None, PKG/name
    yield None, LINUX/'iris_vpu_buffer.c'
    for name in ('IrisBuffers', 'IrisCore', 'IrisHfi', 'IrisIova', 'IrisMmu', 'IrisSession', 'IrisSystem', 'IrisVpu'):
        yield None, IRIS/'src'/(name + '.c')
    for name in ('IrisMedia', 'VtHost', 'VtParavirt'):
        yield None, IRIS/'kernel'/(name + '.cpp')


def compile_unit(pair, cellular, incremental=False, bluetooth=False):
    record, source = pair
    if not record:
        record = BOOT/('MarbleMetal.command.json' if source.suffix == '.c' else 'MarbleDisplay.command.json')
    record = k.unit_record(record, source.stem)
    flags = ['-I'+str(folder) for folder in INCLUDES] + ['-I'+str(OUT)]
    if source.stem in ('MarbleBacklight', 'MarbleQrtr', 'MarbleAdsp', 'MarbleSsc', 'NativeHomeInput', 'MarbleHid18'):
        flags += ['-DMARBLE_ALS_BRIDGE=1']
    if bluetooth and source.stem in ('MarbleMetal', 'MarbleHid18'):
        flags.append('-DMARBLE_BLUETOOTH=1')
    if source.stem.startswith(('MarbleBluetooth', 'qbt_', 'btqca')):
        flags += ['-I'+str(SRC/'QcaBluetooth'/folder) for folder in ('include', 'src', 'shim', 'out/linux')]
    qcom, slots = cellular
    flags += ['-I'+str(folder) for folder in (PKG, PKG/'audio', qcom/'baseband', qcom/'ipa', source.parent)]
    if source.stem == 'MarbleUiPolicy27' and SYSTEM['build'] == '24C101':
        flags.append('-DMARBLE_CACHE_24C101=1')
    if source.stem == 'MarbleRuntime18':
        flags.append('-DMARBLE_CELLULAR=1')
    if source.stem == 'MarbleAudio':
        flags += ['-DMARBLE_VOICE_INPUTS=1', '-Oz']
    if source.stem == 'coachz_baseband':
        flags += ['-DCBS_CHIP_ID=0x001FE0E1u', '-Oz']
    if source.stem == 'MarbleCodecDevice':
        return k.compile_source(record, source, flags, late_init=True, audio_slots=slots, incremental=incremental)
    if source.stem == 'MarbleBootWatchdog':
        flags += ['-Dmarble_original_watchdog_start=marble_original_watchdog_initialize']
    if source.is_relative_to(IRIS) or source.stem.startswith('MarbleVideo'):
        flags += ['-Wno-error']
    return k.compile_source(record, source, flags, source.stem in LATE, incremental=incremental)


def archive_replace(target, objects):
    if not objects:
        return
    if target.is_file():
        names = subprocess.check_output(['ar', 't', target], text=True).splitlines()
        members = set(names)
        if len(members) != len(names):
            raise ValueError(f'Duplicate archive member in {target}')
        stale = []
        for obj in objects:
            name = Path(obj).name
            alt = name[:-7] + '.o' if name.endswith('.late.o') else name[:-2] + '.late.o'
            if alt in members:
                stale.append(alt)
        if stale:
            subprocess.run(['ar', 'd', target, *stale], check=True)
    subprocess.run(['ar', 'rcs', target, *objects], check=True)


def prepare_cellular(out, voice_dir):
    import audio_abi as abi
    import build_ioaudio as audio
    from marble_xigua import prepare_bridge, qcom_source

    qcom = qcom_source()
    extra_units = []
    bridge = prepare_bridge(qcom, out)
    from prepare_marble_voice import header
    voice = Path(voice_dir).resolve()
    from prepare_marble_speaker import feedback_header, speaker_header

    speaker_header(voice.parent/'vendor_acdb', out/'MarbleSpeakerInputs.inc')
    feedback_header(voice.parent/'vendor_acdb', out/'MarbleFeedbackInputs.inc')
    inc = out/'MarbleVoiceInputs.inc'
    if not inc.is_file():
        header(voice/'single.pack', inc, voice)
    audio.prepare(out)
    slots = audio.stock(abi.Collection(abi.DEFAULT_KERNELCACHE), abi.derive_class)
    extra_units.extend((None, PKG/name) for name in ('MarbleModem.cpp', 'MarbleCodecDevice.cpp', 'MarbleIpaFirmware.c'))
    extra_units.append((None, bridge))
    return extra_units, (qcom, slots), audio, abi
