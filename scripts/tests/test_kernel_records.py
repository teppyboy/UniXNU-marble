import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_board as board
import kernel_toolchain as k
from target import DEPLOYMENT_TARGET, IOS_TARGET


class Records(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.src = self.root/'Input.cpp'
        self.src.touch()
        self.out = self.root/'out'
        self.out.mkdir()
        self.record = self.root/'Input.mj.json'
        self.args = [sys.executable, '-xc++', str(self.src), '-o', 'old.o', '-c',
                     '-arch', 'arm64e', '-mkernel', '--target='+IOS_TARGET+'.0',
                     '-mios-version-min='+DEPLOYMENT_TARGET, '-D', 'XNU_ARM64_16K_PAGES=1',
                     '-D', 'KERNEL', '-D', 'EXAMPLE=1']
        self.data = {'directory': str(self.root), 'file': str(self.src), 'output': 'old.o', 'arguments': self.args}
        self.record.write_text(json.dumps(self.data)+',\n')
        self.enterContext(patch.object(k, 'OUT', self.out))
        self.clang = self.enterContext(patch.object(k, 'native_clang', return_value=sys.executable))
        self.enterContext(patch.dict(os.environ, MARBLE_RECORDS=str(self.root)))

    def test_native_language(self):
        c = self.root/'Input.c'
        c.touch()
        def validate(src, *language):
            k.validate_native([self.args[0], *language, str(src), *self.args[3:]],
                              str(src), 'old.o', self.root)
        validate(c, '-xc')
        validate(c, '-x', 'c')
        validate(self.src, '-xc++')
        for src, language in [(c, []), (c, ['-xc++']), (self.src, ['-xc']),
                              (c, ['-xc', '-x', 'c']), (c, ['-xc', '-xc++']),
                              (self.src, ['-xc++', '-xc++']), (c, ['-x', 'objective-c'])]:
            with self.subTest(language=language), self.assertRaises(ValueError):
                validate(src, *language)

    def test_bsd_warning_options(self):
        for option in ('-Warray-bounds-pointer-arithmetic', '-Wconditional-uninitialized'):
            with self.subTest(option=option):
                k.validate_native([*self.args, option], str(self.src), 'old.o', self.root)
                with self.assertRaises(ValueError):
                    k.validate_native([*self.args, option+'=other'], str(self.src), 'old.o', self.root)

    def test_membership(self):
        boot = self.root/'legacy'
        boot.mkdir()
        for name in ('Input', 'Other'):
            (boot/(name+'.command.json')).write_text(json.dumps({'source': '/kits/marble/'+name+'.cpp'}))
        (self.root/'ArmCpu.mj.json').touch()
        (self.root/'ArmDTPlatform.mj.json').touch()
        with patch.object(board, 'BOOT', boot):
            pairs = [(p, s) for p, s in board.board_sources() if p]
        self.assertEqual(pairs, [(self.record, board.PKG/'Input.cpp'),
                                 (boot/'Other.command.json', board.PKG/'Other.cpp')])
        with self.assertRaises(ValueError):
            board.check_units(pairs+[(None, self.root/'Input.c')])

    def test_legacy_roots(self):
        roots = k.legacy_roots('/old/outputs/sdk/tree/build/x')
        self.assertEqual(k.relocate('/old/outputs/sdk/tree/build/gpu', roots), str(k.BUILD/'gpu'))
        for bad in ('/stale/outputs/sdk/tree/build/x', '/long/old/outputs/sdk/tree/build/x',
                    '/old/outputs/sdk2/tree/build/x'):
            with self.assertRaises(ValueError):
                k.relocate(bad, roots)
        self.assertEqual(k.relocate('/old/outputs/sdk/tree/build/xnu/ios-obj-extra', roots),
                         str(k.BUILD/'xnu/ios-obj-extra'))
        with self.assertRaises(ValueError):
            k.legacy_roots('/old/tree/build/x')

    def test_gpu_outputs(self):
        records = [self.root/(s+'.command.json') for s in ('MarbleGpu', 'MarbleGmu')]
        for record in records:
            record.write_bytes(self.record.read_bytes())
        board.check_units(zip(records, [self.root/'A.cpp', self.root/'B.cpp'], strict=True))
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            board.check_units((r, None) for r in records)

    def test_gpu_wrong_unit(self):
        (self.root/'MarbleGpu.mj.json').write_bytes(self.record.read_bytes())
        with self.assertRaisesRegex(ValueError, 'GPU source'):
            k.gpu_record(self.root/'MarbleGpu.cpp')

    def test_gpu_accelerator(self):
        source = self.out/'NativeAdrenoAccelerator.cpp'
        driver = self.root/'Adreno740'/source.name
        driver.parent.mkdir()
        driver.write_text('#include "../AdrenoMetal/OriginalAcceleratorABI.h"')
        self.args[2] = self.data['file'] = str(source)
        record = self.root/(source.stem+'.mj.json')
        record.write_text(json.dumps(self.data))
        with patch.object(k, 'SHARED', self.root), patch.object(k, 'compiler_id', return_value='test'), \
                patch.object(k.subprocess, 'run') as run:
            run.return_value.returncode = 0
            self.assertEqual(k.compile_source(k.gpu_record(source), source), source.with_suffix('.late.o'))
            self.assertEqual(source.read_text(), '#include "OriginalAcceleratorABI.h"')
            flags = run.call_args_list[0].args[0]
            self.assertIn(str(source), flags)
            self.assertEqual(flags[flags.index('-o') + 1], str(source.with_suffix('.o')))

    def test_conflicts(self):
        with patch.object(k.subprocess, 'run') as run:
            for flag, value in [('-D', 'XNU_TARGET_OS_OSX=1'), ('-U', '__LP64__'),
                                ('-D', 'XNU_PLATFORM_MacOSX'), ('-D', 'XNU_ARM64_64K_PAGES')]:
                for extra in ([flag, value], [flag+value]):
                    with self.subTest(extra=extra), self.assertRaises(ValueError):
                        k.compile_source(self.record, extra=extra)
            run.assert_not_called()

    @unittest.skipUnless(sys.platform == 'darwin', 'Apple clang')
    def test_system_header(self):
        import subprocess
        clang = subprocess.check_output(['xcrun', '--find', 'clang'], text=True).strip()
        self.clang.return_value = self.args[0] = clang
        self.args.extend(['-idirafter', str(self.root)])
        self.record.write_text(json.dumps(self.data))
        self.src.write_text('#include <number.h>\nint n = NUMBER;\n')
        header = self.root/'number.h'
        header.write_text('#define NUMBER 1\n')
        obj = k.compile_source(self.record, incremental=True)
        before = obj.read_bytes()
        header.write_text('#define NUMBER 2\n')
        k.compile_source(self.record, incremental=True)
        after = obj.read_bytes()
        self.assertNotEqual(before, after)
        self.assertEqual(after, k.compile_source(self.record).read_bytes())

    def test_mixed_roots(self):
        with patch.object(k.subprocess, 'run', return_value=k.subprocess.CompletedProcess([], 0)) as run:
            for family in ('gpu', 'storage'):
                root = '/'+family+'/outputs/sdk'
                cwd = root+'/tree/build/'+family
                src = root+'/tree/kits/marble/Input.cpp'
                record = self.root/(family+'.command.json')
                record.write_text(json.dumps({'directory': cwd, 'source': src,
                    'arguments': [sys.executable, src, '-o', 'old.o', '-I'+root+'/xnu/include']}))
                k.compile_source(record)
                self.assertEqual(run.call_args.kwargs['cwd'], str(k.BUILD/family))
                self.assertIn('-I'+str(k.XNU_16K_DIR/'source/include'), run.call_args.args[0])
            with self.assertRaises(ValueError):
                k.relocate('/long/gpu/outputs/sdk/tree/build/gpu', k.legacy_roots(cwd))

    def test_link_roots(self):
        flags, archives = k.link_inputs('clang -L/link/outputs/sdk/tree/build/lib',
                                         '-Wl,-force_load,/link/outputs/sdk/tree/build/gpu/a.a')
        self.assertEqual(flags, ['-L'+str(k.BUILD/'lib')])
        self.assertEqual(archives, ['-Wl,-force_load,'+str(k.BUILD/'gpu/a.a')])
        with self.assertRaises(ValueError):
            k.link_inputs('clang /a/outputs/sdk/tree/build/x', '/b/outputs/sdk/tree/build/y')

    def test_link_requires_lto_consistency(self):
        sdk = self.root / 'sdk'
        build = sdk / 'tree/build'
        out = self.root / 'work/kernel'
        out.mkdir(parents=True)
        link_dir = build / 'xnu/ios-release-obj/RELEASE_ARM64_BCM2837/mach.release.bcm2837.link'
        link_dir.mkdir(parents=True)
        anchor = '/old/outputs/sdk/tree/build'
        export = '-Wl,-exported_symbols_list,' + anchor + '/all-kpi.exp'
        lto_flags = ('-Wl,-object_path_lto,' + anchor + '/xnu/lto.o '
                     '-Wl,-dead_strip,-no_dead_strip_inits_and_terms ' + export)
        archives = ('-Wl,-force_load,' + anchor + '/marble-gpu/libMarbleGpu.a '
                    + anchor + '/marble-boot/libMarbleBoot.a')
        flags_file = link_dir.parent / '.LDFLAGS'
        archives_file = link_dir / 'mach.release.bcm2837.linkarchives'
        flags_file.write_text('clang ' + lto_flags)
        archives_file.write_text(archives)
        for name, value in (('ROOT', sdk), ('BUILD', build), ('OUT', out), ('TREE', sdk / 'tree'),
                            ('BASE', link_dir.parent), ('LINK', link_dir)):
            self.enterContext(patch.object(k, name, value))
        core = link_dir / 'mach.release.bcm2837.a'
        ok = k.subprocess.CompletedProcess([], 0)
        with patch.object(k, 'archive_members', return_value=['justlto.o', 'a.o']), \
                patch.object(k.subprocess, 'run', return_value=ok) as run:
            k.link(('marble-gpu', 'marble-boot'), core)
        final = ' '.join(map(str, next(call.args[0] for call in run.call_args_list
                     if any('swap_end' in str(arg) for arg in call.args[0]))))
        self.assertIn('-Wl,-object_path_lto,' + str(out / 'lto.o'), final)
        self.assertIn('-Wl,-exported_symbols_list,' + str(sdk / 'board-release.exports'), final)
        self.assertIn('-Wl,-force_load,' + str(out / 'libMarbleGpu.a'), final)
        self.assertIn(str(out / 'libMarbleBoot.a'), final)
        self.assertIn('-Wl,-force_load,' + str(core), final)

        flags_file.write_text('clang ' + export)
        with patch.object(k, 'archive_members', return_value=['justlto.o', 'a.o']), \
                self.assertRaisesRegex(ValueError, 'PRE_LTO'):
            k.link(('marble-gpu', 'marble-boot'), core)
        flags_file.write_text('clang ' + lto_flags)
        with patch.object(k, 'archive_members', return_value=['a.o']), \
                self.assertRaisesRegex(ValueError, 'PRE_LTO'):
            k.link(('marble-gpu', 'marble-boot'), core)
        archives_file.write_text('-Wl,-force_load,' + anchor + '/marble-gpu/libMarbleGpu.a')
        with patch.object(k, 'archive_members', return_value=['justlto.o', 'a.o']), \
                self.assertRaisesRegex(ValueError, 'marble-boot'):
            k.link(('marble-gpu', 'marble-boot'), core)

        flags_file.write_text('clang ' + lto_flags.replace(export, ''))
        archives_file.write_text(archives)
        with patch.object(k, 'archive_members', return_value=['justlto.o', 'a.o']), \
                patch.object(k.subprocess, 'run', return_value=ok) as run:
            k.link(('marble-gpu', 'marble-boot'), core)
        final = ' '.join(map(str, next(call.args[0] for call in run.call_args_list
                     if any('swap_end' in str(arg) for arg in call.args[0]))))
        self.assertIn('-Wl,-exported_symbols_list,' + str(sdk / 'board-release.exports'), final)

        wifi = self.root / 'wifi.a'
        wifi.write_bytes(b'archive')
        with patch.object(k, 'archive_members', return_value=['justlto.o', 'a.o']), \
                patch.object(k.subprocess, 'run', return_value=ok) as run:
            k.link(('marble-gpu', 'marble-boot'), core, extra_archives=(wifi,))
        command = next(call.args[0] for call in run.call_args_list
                       if any('swap_end' in str(arg) for arg in call.args[0]))
        self.assertEqual(command[-3:], [str(wifi), '-o', out / 'kernel.unstripped'])
        self.assertIn('-Wl,-force_load,' + str(core), command)
        with patch.object(k, 'archive_members', return_value=['justlto.o', 'a.o']), \
                self.assertRaisesRegex(ValueError, 'Link archive absent'):
            k.link(('marble-gpu', 'marble-boot'), core, extra_archives=(self.root / 'missing.a',))

    def test_invalid(self):
        for change in ({'arguments': [str(self.root/'clang'), *self.args[1:]]}, {'directory': '.'},
                       {'output': 'wrong'}, {'arguments': self.args[:-6]}, {'file': 'wrong'}):
            self.record.write_text(json.dumps(self.data | change))
            with self.assertRaises(ValueError):
                k.compile_source(self.record)

    def test_merged_options(self):
        for flag in ('-D__arm64e__=0', '-DARM64_BOARD_CONFIG_OTHER', '-oother', '-MFbad', '-MJbad', '-E', '-S', '@args', '-fplugin=x',
                     '-save-temps', '-Bbad', '-Xclang', '--target=bad',
                     '-UXNU_ARM64_16K_PAGES', '-DXNU_ARM64_16K_PAGES=0', '-unknown'):
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                k.compile_source(self.record, extra=[flag])

    def test_cache(self):
        header = self.root/'local.h'
        header.touch()
        obj = self.out/'Override.o'
        src = self.root/'Override.cpp'
        src.touch()
        dep = obj.with_suffix('.d')
        stamp = obj.with_suffix('.flags')

        def compile(args, **kwargs):
            self.assertEqual(kwargs['cwd'], str(self.root))
            self.assertEqual(args[2:5], [str(src), '-o', str(obj)])
            self.assertEqual(args[-6:-3], ['-D', 'EXAMPLE=1', '-DEXTRA=1'])
            dep.write_text(f'{obj}: Override.cpp local.h\n')
            obj.touch()
            return k.subprocess.CompletedProcess(args, 0)

        def build(**kw):
            return k.compile_source(self.record, src, ['-DEXTRA=1'], incremental=True, **kw)

        with patch.object(k.subprocess, 'run', side_effect=compile) as run:
            self.assertEqual(build(), obj)
            build()
            self.assertEqual(run.call_count, 1)
            self.assertTrue(obj.with_suffix('.log').exists())
            header.unlink()
            run.reset_mock()
            build()
            run.assert_called_once()
            header.touch()
            for bad in (f'{obj}: Override.cpp', '', ':', 'wrong: local.h', f'{obj}:', f'{obj}: local.h\\'):
                dep.write_text(bad)
                run.reset_mock()
                build()
                run.assert_called_once()
            with self.assertRaises(ValueError):
                k.compile_source(self.record, src, ['-o', str(obj)])
            with patch.object(k, 'compiler_id', return_value='changed'):
                build()
                self.assertEqual(run.call_count, 2)
            run.side_effect = [k.subprocess.CompletedProcess([], 0), RuntimeError()]
            with self.assertRaises(RuntimeError):
                build(late_init=True)
            self.assertFalse(stamp.exists())
