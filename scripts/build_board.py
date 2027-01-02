"""Build the marble board sources with the kernel SDK and ABI bindings."""
import json
import os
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
            SRC/'QcomGeniSpi', SRC/'GopFramebuffer', IRIS/'include', IRIS/'shim',
            IRIS/'kernel', LINUX]
PREPARED = ('MarbleAdsp', 'NativeResident')
# Board boot units: source paths relative to DEVICE; PREPARED units compile the
# staged copy in OUT. board_sources() still accepts extra legacy BOOT records.
BOOT_UNITS = (
    'package/GeniI2c.c',
    'package/KeyStoreEvents.cpp',
    'package/MarbleAdsp.cpp',
    'package/MarbleAppPublication.c',
    'package/MarbleAppsSmmu.c',
    'package/MarbleAudio.cpp',
    'package/MarbleBacklight.cpp',
    'package/MarbleBattery.cpp',
    'package/MarbleBatteryProbe.cpp',
    'package/MarbleBattmgr.c',
    'package/MarbleBootWatchdog.cpp',
    'package/MarbleButtons.cpp',
    'package/MarbleCamera.cpp',
    'package/MarbleCameraCci.c',
    'package/MarbleCameraCsi.c',
    'package/MarbleCameraPm8008.c',
    'package/MarbleCameraPower.c',
    'package/MarbleCharging.cpp',
    'package/MarbleCpu.cpp',
    'package/MarbleCpuSleep.c',
    'package/MarbleDisplay.cpp',
    'package/MarbleHaptics.cpp',
    'package/MarbleHapticsRuntime.cpp',
    'package/MarbleHid18.cpp',
    'package/MarbleMetal.c',
    'package/MarbleNativePanel.cpp',
    'package/MarblePanel.cpp',
    'package/MarblePanic27.c',
    'package/MarblePerfHud.cpp',
    'package/MarblePmgr.cpp',
    'package/MarbleQrtr.c',
    'package/MarbleRtc.cpp',
    'package/MarbleRuntime18.cpp',
    'package/MarbleScanout.cpp',
    'package/MarbleSetupPolicy.c',
    'package/MarbleSsc.c',
    'package/MarbleTouch.cpp',
    'package/MarbleUsb.cpp',
    'package/MarbleVideo.cpp',
    'package/MarbleVideoCc.c',
    'package/MarbleVideoFirmware.c',
    'package/MarbleVideoToolbox.cpp',
    'package/MarbleVrr.cpp',
    'package/MarbleWifi.cpp',
    'package/MarbleWifiFirmware.c',
    'package/MarbleWifiNet.cpp',
    'package/MarbleWifiRuntime.cpp',
    'package/NativeHomeInput.cpp',
    'package/NativeLegacyDisplayHelpers.cpp',
    'package/NativeResident.cpp',
    'package/QcomGlink.c',
    'package/QcomMdt.c',
    'package/QcomQmp.c',
    'package/QcomQrtr.c',
    'package/QcomRpmh.c',
    'package/QcomSmem.c',
    'package/QcomSmp2p.c',
    'package/RootWatchdogPolicy.c',
    'package/RuntimeUsb.cpp',
    'package/audio/ShengAudioReach.c',
    'package/audio/ShengGpr.c',
    'package/runtime/MarbleUiPolicy27.c',
    'shared/sources/AppleKeyStoreState/NativeKeyStoreEvents.cpp',
    'shared/sources/GopFramebuffer/NativeLegacyDisplay.cpp',
    'shared/sources/QcomGeniSpi/GeniSpi.c',
    'shared/sources/QcomIris/deps/linux/drivers/media/platform/qcom/iris/iris_vpu_buffer.c',
    'shared/sources/QcomIris/kernel/IrisMedia.cpp',
    'shared/sources/QcomIris/kernel/VtHost.cpp',
    'shared/sources/QcomIris/kernel/VtParavirt.cpp',
    'shared/sources/QcomIris/src/IrisBuffers.c',
    'shared/sources/QcomIris/src/IrisCore.c',
    'shared/sources/QcomIris/src/IrisHfi.c',
    'shared/sources/QcomIris/src/IrisIova.c',
    'shared/sources/QcomIris/src/IrisMmu.c',
    'shared/sources/QcomIris/src/IrisSession.c',
    'shared/sources/QcomIris/src/IrisSystem.c',
    'shared/sources/QcomIris/src/IrisVpu.c',
    'shared/sources/SoftwareAES/NativeAES.cpp',
)


def check_units(units):
    seen = set()
    for record, override in units:
        source, obj = k.unit_paths(k.read_record(record) if override is None else None, override)
        key = obj.name.casefold()
        if key in seen:
            raise ValueError(f'Duplicate kernel output: {source.stem}')
        seen.add(key)


def board_sources():
    seen = set()
    for relative in BOOT_UNITS:
        source = Path(relative)
        if source.stem in PREPARED:
            source = OUT/source.name
        else:
            source = DEVICE/relative
        record = BOOT/(source.stem + '.command.json')
        yield k.unit_record(record if record.is_file() else None, source.stem), source
        seen.add(source.stem)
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
        elif old.stem == 'MarbleCpuPowerProfile':
            source = PKG/'MarbleCpuSleep.c'
        elif old.stem.startswith(('MarbleBluetooth', 'qbt_', 'btqca')):
            continue
        elif old.stem == 'MarbleUiPolicy27':
            source = PKG/'runtime/MarbleUiPolicy27.c'
        elif (old.stem in ('MarbleModem', 'MarbleCodecDevice', 'MarbleIpaFirmware', 'coachz_baseband',
                            'MarbleSdxQrtr')
              or group == 'runtime' or group.endswith(('-runtime', '-display', '-ioav'))
              or old.stem in ('MarbleSurfaceClock', 'MarbleSystemOS', 'MarbleUiPolicy')):
            continue
        if source.stem in seen:
            continue
        yield k.unit_record(record, source.stem), source
        seen.add(source.stem)


def unit_late(source):
    return source.stem in LATE or source.stem in (
        'MarbleBacklight', 'NativeAdrenoAccelerator', 'NativeLegacyDisplay', 'NativeGOPPresenter')


BLUETOOTH_CALLERS = ('MarbleMetal', 'MarbleHid18')
BLUETOOTH_EXPORTS = ('_native_marble_bluetooth_start', '_native_marble_bluetooth_addon_ready')


def unit_flags(source, cellular, bluetooth=False):
    flags = ['-I'+str(folder) for folder in INCLUDES] + ['-I'+str(OUT)]
    if source.stem in ('MarbleBacklight', 'MarbleQrtr', 'MarbleAdsp', 'MarbleSsc', 'NativeHomeInput', 'MarbleHid18'):
        flags += ['-DMARBLE_ALS_BRIDGE=1']
    if bluetooth and source.stem in BLUETOOTH_CALLERS:
        flags.append('-DMARBLE_BLUETOOTH=1')
    if source.stem.startswith(('MarbleBluetooth', 'qbt_', 'btqca')):
        flags += ['-I'+str(SRC/'QcaBluetooth'/folder) for folder in ('include', 'src', 'shim', 'out/linux')]
    qcom, _ = cellular
    flags += ['-I'+str(folder) for folder in (PKG, PKG/'audio', ROOT/'marble-hid/include',
                                              qcom/'baseband', qcom/'ipa', source.parent)]
    if source.stem == 'MarbleUiPolicy27' and SYSTEM['build'] == '24C101':
        flags.append('-DMARBLE_CACHE_24C101=1')
    if source.stem == 'MarbleRuntime18':
        flags.append('-DMARBLE_CELLULAR=1')
    if source.stem == 'MarbleAudio':
        flags += ['-DMARBLE_VOICE_INPUTS=1', '-Oz']
    if source.stem == 'coachz_baseband':
        flags += ['-DCBS_CHIP_ID=0x001FE0E1u', '-Oz']
    if source.stem == 'MarbleBootWatchdog':
        flags += ['-Dmarble_original_watchdog_start=marble_original_watchdog_initialize']
    if source.is_relative_to(IRIS) or source.stem.startswith('MarbleVideo'):
        flags += ['-Wno-error']
    return flags


def compile_unit(pair, cellular, incremental=False, bluetooth=False):
    record, source = pair
    if not record:
        record = BOOT/('MarbleMetal.command.json' if source.suffix == '.c' else 'MarbleDisplay.command.json')
    record = k.unit_record(record, source.stem)
    flags = unit_flags(source, cellular, bluetooth)
    if source.stem == 'MarbleCodecDevice':
        return k.compile_source(record, source, flags, late_init=True, audio_slots=cellular[1], incremental=incremental)
    return k.compile_source(record, source, flags, unit_late(source), incremental=incremental)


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
    if not (voice / 'single.pack').is_file():
        raise ValueError(
            f'Missing voice pack {voice / "single.pack"}. '
            'Set MARBLE_VOICE_DIR to the Forte packs directory (see README.md)')
    acdb_dir = Path(os.environ.get('MARBLE_ACDB_DIR', voice.parent / 'vendor_acdb')).resolve()
    if not (acdb_dir / 'Forte_acdb_cal.acdb').is_file():
        raise ValueError(
            f'Missing Forte ACDB {acdb_dir / "Forte_acdb_cal.acdb"}. '
            'Set MARBLE_ACDB_DIR or place vendor_acdb beside MARBLE_VOICE_DIR (see README.md)')
    from prepare_marble_speaker import feedback_header, speaker_header

    speaker_header(acdb_dir, out/'MarbleSpeakerInputs.inc')
    feedback_header(acdb_dir, out/'MarbleFeedbackInputs.inc')
    inc = out/'MarbleVoiceInputs.inc'
    if not inc.is_file() or (voice / 'single.pack').stat().st_mtime_ns > inc.stat().st_mtime_ns:
        header(voice/'single.pack', inc, voice)
    audio.prepare(out)
    slots = audio.stock(abi.Collection(abi.DEFAULT_KERNELCACHE), abi.derive_class)
    extra_units.extend((None, PKG/name) for name in ('MarbleModem.cpp', 'MarbleCodecDevice.cpp', 'MarbleIpaFirmware.c'))
    extra_units.append((None, bridge))
    extra_units.append((None, bridge.parent.parent / 'transport' / 'MarbleSdxQrtr.c'))
    return extra_units, (qcom, slots), audio, abi
