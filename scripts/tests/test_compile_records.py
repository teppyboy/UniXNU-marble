import hashlib
import inspect
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import abi_headers
import build_board as board
import build_device as build
import build_marble_firmware as firmware
import generate_compile_records as records
import kernel_toolchain as k
from target import DEPLOYMENT_TARGET, IOS_TARGET

REPO = Path(__file__).resolve().parents[2]
FAKE_CLANG = '''#!{python}
import json, sys
from pathlib import Path
args = sys.argv[:]
i = args.index('-MJ')
mj = Path(args[i + 1])
del args[i:i + 2]
src = next(a for a in args[1:] if a.endswith(('.c', '.cpp')))
out = args[args.index('-o') + 1]
Path(out).write_bytes(b'obj')
data = {{'directory': str(Path.cwd()), 'file': src, 'output': out, 'arguments': args}}
mj.write_text(json.dumps(data) + ',\\n')
'''


class CompileRecords(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.clang = self.root / 'clang'
        self.clang.write_text(FAKE_CLANG.format(python=sys.executable))
        self.clang.chmod(self.clang.stat().st_mode | stat.S_IXUSR)
        self.src = self.root / 'Input.c'
        self.src.write_text('int input;')
        self.obj = self.root / 'old.o'
        self.args = [
            str(self.clang), '-xc++', '-std=gnu++2b', '--driver-mode=g++',
            '-fsized-deallocation', '-fapple-kext', '-fc++-static-destructors=none',
            '-g', '-nostdlibinc', '-ferror-limit=10000', '-fno-builtin', '-fno-common',
            '-ftrivial-auto-var-init=zero', '-fsigned-bitfields', '-fmerge-all-constants',
            '-mno-implicit-sme', '-momit-leaf-frame-pointer', '-fno-strict-aliasing',
            '-mkernel', '-O2', '-mlinker-version=1166.2', '-c', '-arch', 'arm64e',
            '-D', 'XNU_ARM64_16K_PAGES=1', '-D', 'KERNEL',
            '--target=' + IOS_TARGET + '.0', '-mios-version-min=' + DEPLOYMENT_TARGET,
            '-idirafter', str(self.root / 'missing/support'), '-MJ', 'old.mj.json',
            str(self.src), '-o', str(self.obj),
        ]
        self.template = self.root / 'template.json'
        self.template.write_text(json.dumps({
            'directory': str(self.root), 'file': str(self.src),
            'output': str(self.obj), 'arguments': self.args}))
        self.enterContext(patch.object(k, 'native_clang', return_value=str(self.clang)))

    def test_emit_converts_c_and_keeps_flags(self):
        job = {'stem': 'Unit', 'recipe': self.template, 'source': self.src,
               'language': 'c', 'group': 'marble-boot', 'flags': ['-DMARBLE_IOS27=1']}
        entry = records.emit([job], self.root / 'out')['Unit']
        record = k.record_json(self.root / 'out/marble-boot/obj/Unit.command.json')
        self.assertEqual(record['file'], str(self.src))
        self.assertEqual(record['output'], str(self.root / 'out/marble-boot/obj/Unit.o'))
        self.assertIn('-xc', record['arguments'])
        self.assertIn('-std=gnu11', record['arguments'])
        self.assertNotIn('-xc++', record['arguments'])
        self.assertNotIn('-fapple-kext', record['arguments'])
        self.assertNotIn('-idirafter', record['arguments'])
        self.assertIn('-DMARBLE_IOS27=1', record['arguments'])
        self.assertTrue((self.root / 'out/marble-boot/obj/Unit.o').is_file())
        self.assertEqual(set(entry), {'group', 'language', 'source', 'record', 'object', 'late'})
        self.assertFalse(entry['late'])

    def test_boot_jobs_use_build_board_flags_and_recipe_overrides(self):
        data = records.load_recipes()
        tree = self.root / 'tree'
        audio = self.root / 'MarbleAudio.cpp'
        audio.write_text('int audio;')
        sleep = self.root / 'MarbleCpuSleep.c'
        sleep.write_text('int sleep;')
        backlight = self.root / 'MarbleBacklight.cpp'
        backlight.write_text('int backlight;')
        jobs = records.boot_jobs(data, tree, (Path('/qcom'), ()),
                                 [(None, audio), (None, sleep), (None, backlight)])
        by_stem = {job['stem']: job for job in jobs}
        self.assertIn('-DMARBLE_VOICE_INPUTS=1', by_stem['MarbleAudio']['flags'])
        self.assertIn('-Oz', by_stem['MarbleAudio']['flags'])
        self.assertTrue(all('-DMARBLE_IOS27=1' in job['flags'] for job in jobs))
        self.assertEqual(by_stem['MarbleAudio']['recipe'],
                         tree / data['templates']['iokit'])
        self.assertEqual(by_stem['MarbleCpuSleep']['recipe'],
                         tree / data['templates']['osfmk'])
        self.assertEqual(by_stem['MarbleCpuSleep']['language'], 'c')
        self.assertTrue(by_stem['MarbleBacklight']['late'])
        self.assertFalse(by_stem['MarbleAudio']['late'])
        with self.assertRaisesRegex(ValueError, 'late differs'):
            records.boot_jobs({'templates': data['templates'],
                               'units': {'MarbleAudio': {'late': True}}},
                              tree, (Path('/qcom'), ()), [(None, audio)])

    def test_recipe_is_only_per_unit_overrides(self):
        data = records.load_recipes()
        self.assertEqual(set(data), {'schema', 'templates', 'units'})
        self.assertNotIn('trial', json.dumps(data))
        self.assertNotIn('provenance', json.dumps(data))
        self.assertLessEqual(len(data['units']), 12)
        for stem, entry in data['units'].items():
            self.assertLessEqual(set(entry), {'template', 'flags', 'late'}, stem)
            self.assertIn(entry.get('template', 'iokit'), data['templates'])
        for relative in data['templates'].values():
            self.assertFalse(relative.startswith('/'), relative)
            self.assertNotIn('..', Path(relative).parts)
            self.assertTrue(relative.endswith('.json'), relative)
        text = (REPO / 'scripts/compile_recipes.json').read_text()
        for forbidden in ('trial-link', 'package-units', 'marble-build', os.sep + 'tmp' + os.sep,
                          os.sep + 'Users' + os.sep, 'marble-board', 'generated/'):
            self.assertNotIn(forbidden, text)

    def test_unit_lists_come_from_the_build_scripts(self):
        boot = self.root / 'empty-boot'
        boot.mkdir()
        out = self.root / 'kernel-out'
        out.mkdir()
        with patch.object(board, 'BOOT', boot), patch.object(board, 'OUT', out), \
                patch.dict(os.environ, {}, clear=False):
            os.environ.pop('MARBLE_RECORDS', None)
            pairs = list(board.board_sources())
        sources = {source.stem: source for _, source in pairs}
        self.assertEqual(len(sources), 78)
        self.assertEqual(sources['MarbleAdsp'], out / 'MarbleAdsp.cpp')
        self.assertIn('MarbleCamera', sources)
        self.assertIn('MarbleCameraCci', sources)
        self.assertIn('MarbleCameraCsi', sources)
        self.assertIn('MarbleCameraPower', sources)
        self.assertIn('MarbleCameraPm8008', sources)
        self.assertEqual(sources['NativeResident'], out / 'NativeResident.cpp')
        self.assertIn('MarbleVideoCc', sources)
        self.assertIn('IrisVpu', sources)
        self.assertIn('MarbleUiPolicy27', sources)
        self.assertNotIn('MarbleUiPolicy', sources)
        self.assertNotIn('MarbleSystemOS', sources)
        for removed in ('BootProcessProbe', 'BootUiTraceProbe', 'HidHomeProbe',
                        'LegacyDisplayProbe', 'NativeMobileDisplay', 'RootUiSnapshot'):
            self.assertNotIn(removed, sources)
        self.assertIn('MarbleSystemOS.c', build.RUNTIME_UNITS)
        cellular = {'MarbleModem', 'MarbleCodecDevice', 'MarbleIpaFirmware', 'coachz_baseband'}
        bluetooth = {'MarbleBluetooth', 'MarbleBluetoothFirmware', 'btqca', 'qbt_core',
                     'qbt_geni', 'qbt_linux', 'qbt_transport'}
        derived = (set(sources) | {Path(name).stem for name in build.RUNTIME_UNITS}
                   | cellular | bluetooth)
        self.assertEqual(len(derived), 96)
        self.assertLessEqual(set(records.load_recipes()['units']), derived)
        self.assertEqual([source.stem for _, source in build.storage_units(
            REPO, self.root / 'storage')],
            ['MarbleRootDisk', 'MarbleUfs', 'IOBlockStorageDevice'])
        gpu = build.kernel_gpu_sources(self.root / 'kernel', REPO)
        self.assertIn(self.root / 'kernel/NativeAdrenoAccelerator.cpp', gpu)
        self.assertEqual(len({source.stem for source in gpu}), len(gpu))

    def test_wifi_producer_manifest_and_keep_list(self):
        import build_marble_wifi as wifi
        module = self.root / 'wifi'
        (module / 'tools').mkdir(parents=True)
        (module / 'tools/sources-ath11k.txt').write_text(
            '# comment\nath11k:src/foo.c\nmhi:boot.c\nqmi:qmi.c\nsrc/nw_mainline.c\n'
            'mac80211:main.c\ncrypto:aes-siv.c\ngenerated:events.c\n')
        out = self.root / 'objects'
        jobs = wifi.jobs_for(module, out)
        self.assertTrue(all(obj.parent == out for _, obj, _ in jobs))
        self.assertEqual([obj.name for _, obj, _ in jobs],
                         ['ath11k_foo.o', 'mhi_boot.o', 'qmi_qmi.o', 'nw_mainline.o',
                          'mac80211_main.o', 'crypto_aes-siv.o', 'generated_events.o'])
        self.assertIn('-Daes_siv_encrypt=nw_aes_siv_encrypt', jobs[-2][2])
        self.assertIn('_nw_wifi_start', wifi.KEEP)
        self.assertIn('_nw_wifi_poll', wifi.KEEP)
        self.assertNotIn('sock_release', wifi.KEEP)

    def test_shared_staging_signature_and_units(self):
        params = inspect.signature(build.stage_kernel_inputs).parameters
        self.assertEqual(list(params), ['out', 'voice_dir', 'bluetooth'])
        self.assertEqual([p.default for p in params.values()], [None, None, False])
        out = self.root / 'work'
        sdk = self.root / 'sdk'
        (sdk / 'sensor-work/registry').mkdir(parents=True)
        (sdk / 'sensor-work/registry/vendor.bin').write_bytes(b'\x01\x02')
        voice = self.root / 'voice'
        qcom = self.root / 'qcom'
        extra = self.root / 'MarbleModem.cpp'
        bt_unit = self.root / 'MarbleBluetooth.cpp'
        calls = {}
        import marble_board_sources

        def prepare(target):
            calls['prepare'] = target
            (target / 'MarbleAdsp.cpp').write_text('adsp')
            (target / 'NativeResident.cpp').write_text('resident')

        def poster(target):
            calls['poster'] = target
            (target / 'MarblePosterProviders.inc').write_text('poster\n')

        def cellular(target, voice_dir):
            calls['cellular'] = (target, voice_dir)
            return [(None, extra)], (qcom, ['slots']), 'audio', 'abi'

        with patch.object(build, 'SDK', sdk), patch.object(build, 'poster_provider_table', poster), \
                patch.object(board, 'prepare_cellular', cellular), \
                patch.object(marble_board_sources, 'prepare_board_sources', prepare), \
                patch.object(abi_headers, 'generate') as headers, \
                patch.object(build.bt, 'kernel_units', return_value=[(None, bt_unit)]) as bt:
            units, cell, audio, abi = build.stage_kernel_inputs(out, voice, bluetooth=True)
            headers.assert_called_once_with(output=out)
            self.assertEqual((cell, audio, abi), ((qcom, ['slots']), 'audio', 'abi'))
            self.assertEqual(calls['prepare'], out)
            self.assertEqual(calls['poster'], out)
            self.assertEqual(calls['cellular'], (out, voice))
            bt.assert_called_once_with(board.BOOT)
            self.assertIn('vendorBytes[2]', (out / 'MarbleVendorData.inc').read_text())
            self.assertIn('PanelPublishState', (out / 'MarblePanelCommands.inc').read_text())
            self.assertEqual((out / 'MarbleAdsp.cpp').read_text(), 'adsp')
            self.assertEqual(units[0], (None, bt_unit))
            runtime = units[1:-1]
            self.assertEqual(len(runtime), len(build.RUNTIME_UNITS))
            self.assertEqual(runtime[-1], (board.BOOT / 'MarbleSystemOS.command.json',
                                           board.PKG / 'MarbleSystemOS.c'))
            self.assertEqual(units[-1], (None, extra))
            bt.reset_mock()
            units, *_ = build.stage_kernel_inputs(out, voice)
            bt.assert_not_called()
            self.assertNotIn((None, bt_unit), units)

    def test_firmware_producer_checks_pins_and_emits_assembly(self):
        adsp = self.root / 'adsp2.mbn'
        adsp.write_bytes(b'x')
        with self.assertRaisesRegex(ValueError, 'ADSP firmware identity differs'):
            firmware.verify(adsp, self.root)
        with patch.object(firmware, 'ADSP_SHA256', hashlib.sha256(b'x').hexdigest()), \
                patch.object(firmware, 'ADSP_SIZE', 1):
            with self.assertRaisesRegex(ValueError, 'Missing GPU firmware'):
                firmware.verify(adsp, self.root)
            paths = {}
            for name in firmware.GPU_PINS:
                paths[name] = self.root / name
                paths[name].write_text(name)
            with self.assertRaisesRegex(ValueError, 'GPU firmware identity differs'):
                firmware.verify(adsp, self.root)
            with patch.dict(firmware.GPU_PINS,
                            {name: hashlib.sha256(name.encode()).hexdigest()
                             for name in firmware.GPU_PINS}):
                verified_adsp, verified_paths = firmware.verify(adsp, self.root)
            text = firmware.assembly(verified_adsp, verified_paths)
            self.assertIn('_marble_adsp_firmware_size:\n.quad 1', text)
            self.assertIn('.incbin "' + str(paths['gmu_gen70000.bin']) + '"', text)
            self.assertIn('.incbin "' + str(paths['a730_sqe.fw']) + '"', text)
            self.assertIn('.incbin "' + str(paths['a730_zap.mbn']) + '"', text)
            self.assertIn('.quad Lend_gmu-_marble_gmu_firmware', text)

    def test_shared_staging_keeps_xigua_hash_checks(self):
        import marble_xigua
        out = self.root / 'work'
        sdk = self.root / 'sdk'
        (sdk / 'sensor-work/registry').mkdir(parents=True)
        (sdk / 'sensor-work/registry/vendor.bin').write_bytes(b'\x01')
        qcom = self.root / 'qcom'
        qcom.mkdir()
        sdx = self.root / 'sdx'
        (sdx / '.git').mkdir(parents=True)
        xigua = self.root / 'xigua'
        xigua.mkdir()
        (xigua / 'A.inc').write_text('wrong bytes')
        manifest = self.root / 'UPSTREAM.json'
        manifest.write_text(json.dumps({'files': {'A.inc': {
            'path': 'A.inc', 'sha256': hashlib.sha256(b'right bytes').hexdigest()}}}))
        voice = self.root / 'voice'
        import marble_board_sources
        with patch.object(build, 'SDK', sdk), \
                patch.object(abi_headers, 'generate'), \
                patch.object(build, 'poster_provider_table', lambda target: None), \
                patch.object(marble_board_sources, 'prepare_board_sources',
                             lambda target: None), \
                patch.object(marble_xigua, 'qcom_source', return_value=qcom), \
                patch.object(marble_xigua, 'MANIFEST', manifest), \
                patch.object(marble_xigua.subprocess, 'check_output', return_value=b''), \
                patch.dict(os.environ, {'MARBLE_XIGUA': str(xigua), 'MARBLE_SDX70': str(sdx)}), \
                self.assertRaisesRegex(ValueError, 'Unexpected or missing input'):
            build.stage_kernel_inputs(out, voice)


if __name__ == '__main__':
    unittest.main()
