import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_firehose as f


class BuildFirehose(unittest.TestCase):
    def test_manifest_pins_all_inputs(self):
        entries = f.read_manifest()
        self.assertEqual(len(entries), 207)
        prefixes = {key.split('/', 1)[0] for _, key in entries}
        self.assertEqual(prefixes, {'sdk', 'export', 'source', 'libdispatch'})
        self.assertTrue(any(key.startswith('export/libkern/firehose/') for _, key in entries))
        self.assertTrue(any(key == 'libdispatch/src/firehose/firehose_buffer.c' for _, key in entries))

    def test_check_inputs_accepts_matching_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'export'
            (root / 'bsd').mkdir(parents=True)
            target = root / 'bsd' / 'cdefs.h'
            target.write_bytes(b'hello')
            entries = [(hashlib.sha256(b'hello').hexdigest(), 'export/bsd/cdefs.h')]
            self.assertEqual(f.check_inputs(entries, {'export': root}), 1)
            with self.assertRaises(ValueError):
                f.check_inputs([(hashlib.sha256(b'other').hexdigest(), 'export/bsd/cdefs.h')],
                               {'export': root})
            with self.assertRaises(ValueError):
                f.check_inputs(entries, {'export': root / 'missing'})
            with self.assertRaises(ValueError):
                f.check_inputs([(entries[0][0], 'unknown/bsd/cdefs.h')], {'export': root})

    def test_extract_libdispatch_symlinks_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'src'
            src.mkdir()
            work = Path(tmp) / 'work'
            work.mkdir()
            self.assertEqual(f.extract_libdispatch(src, work), f.LIBDISPATCH_DIR)
            link = work / f.LIBDISPATCH_DIR
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), src.resolve())

    def test_extract_libdispatch_rejects_wrong_tarball(self):
        with tempfile.TemporaryDirectory() as tmp:
            tarball = Path(tmp) / 'dispatch.tar.gz'
            tarball.write_bytes(b'not the pinned tarball')
            work = Path(tmp) / 'work'
            work.mkdir()
            with self.assertRaises(ValueError):
                f.extract_libdispatch(tarball, work)

    def test_compile_command_is_release_arm64e(self):
        args = f.compile_command('/tree/.cache/xnu-work', '/tree/build/xnu/ios-release-obj/EXPORT_HDRS',
                                 '/sdk', f.LIBDISPATCH_DIR)
        for required in ('arm64e-apple-ios27.2', '-isysroot', '/sdk', '-Os', '-g',
                         '-mkernel', '-nostdinc', '-DKERNEL=1', '-DDISPATCH_USE_DTRACE=0',
                         '-fdebug-compilation-dir=.',
                         '-ffile-prefix-map=/tree/.cache/xnu-work=xnu/src',
                         '-ffile-prefix-map=/tree/build/xnu/ios-release-obj/EXPORT_HDRS=xnu/obj/EXPORT_HDRS',
                         f'-I{f.LIBDISPATCH_DIR}',
                         '-I/tree/build/xnu/ios-release-obj/EXPORT_HDRS/libkern/firehose',
                         '-I/tree/.cache/xnu-work/EXTERNAL_HEADERS'):
            self.assertIn(required, args)
        self.assertEqual(args[-4:], ['-c', f'{f.LIBDISPATCH_DIR}/src/firehose/firehose_buffer.c',
                                     '-o', 'firehose_buffer.o'])
        self.assertEqual(args[args.index('-MF') + 1], 'deps.d')
        for arg in args:
            self.assertNotIn('DEBUG', arg)
            self.assertNotIn('MACH_ASSERT', arg)

    def test_symbols_and_default_out(self):
        self.assertFalse(f.REQUIRED_DEFS & f.EXPECTED_IMPORTS)
        self.assertEqual(len(f.REQUIRED_DEFS), 8)
        self.assertEqual(len(f.EXPECTED_IMPORTS), 11)
        self.assertEqual(f.DEFAULT_OUT.parts[-6:],
                         ('fakeroot', 'usr', 'local', 'lib', 'kernel', 'libfirehose_kernel.a'))
        self.assertTrue(str(f.DEFAULT_OUT).endswith(
            'inputs/sdk/tree/.cache/fakeroot/usr/local/lib/kernel/libfirehose_kernel.a'))


if __name__ == '__main__':
    unittest.main()
