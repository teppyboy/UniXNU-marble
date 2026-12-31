import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_libpthread_release as b


class LibpthreadRelease(unittest.TestCase):
    def test_installhdrs_is_release(self):
        args = b.installhdrs_command(Path('/out'), Path('/av/availability.pl'), 1)
        for required in ('KERNEL_CONFIGS=RELEASE', 'ARCH_CONFIGS=ARM64', 'MACHINE_CONFIGS=BCM2837',
                         'ARCH_STRING_FOR_CURRENT_MACHINE_CONFIG=arm64e',
                         'RC_ProjectSourceVersion=12377.121.6',
                         'DEPLOYMENT_TARGET_FLAGS=-miphoneos-version-min=27.2 -DXNU_TARGET_OS_IOS',
                         'CFLAGS_EXTRA=-DXNU_ARM64_16K_PAGES=1',
                         'XNU_AVAILABILITY_PL=/av/availability.pl'):
            self.assertIn(required, args)
        for arg in args:
            self.assertNotIn('DEVELOPMENT', arg)
            self.assertNotIn('DEBUG', arg)
            self.assertNotIn('MACH_ASSERT', arg)

    def test_compile_flags_are_release_arm64e(self):
        args = b.compile_command(Path('/out'), '/sdk', 'src/kern/kern_synch.c', 'kern_synch.o')
        for required in ('arm64e-apple-ios27.2', '-O2', '-mkernel', '-DKERNEL=1',
                         '-Dcurrent_uthread=pthread_kext_current_uthread',
                         '-Dpthread_kern=pthread_kext_pthread_kern',
                         '-I/out/dst/System/Library/Frameworks/Kernel.framework/Versions/A/PrivateHeaders'):
            self.assertIn(required, args)
        self.assertLess(args.index('-Isrc/private'), args.index('-I/out/dst/System/Library/Frameworks/Kernel.framework/Versions/A/PrivateHeaders'))
        self.assertEqual(args[-4:], ['-c', 'src/kern/kern_synch.c', '-o', 'kern_synch.o'])
        self.assertEqual(args[args.index('-MF') + 1], 'kern_synch.d')
        for arg in args:
            self.assertNotIn('DEBUG', arg)
            self.assertNotIn('MACH_ASSERT', arg)

    def test_bootstrap_recipe_requires_release(self):
        recipe = {'file': '/x/kern_sysctl.c', 'arguments': ['clang', '/x/kern_sysctl.c', '-D', 'RELEASE', '-O2']}
        b.check_bootstrap_recipe(recipe)
        for defines in (['DEBUG'], ['MACH_ASSERT'], ['DEBUG=1'], ['RELEASE', 'MACH_ASSERT=1'], []):
            bad = {'file': '/x/kern_sysctl.c',
                   'arguments': ['clang', '/x/kern_sysctl.c', *[v for d in defines for v in ('-D', d)]]}
            with self.subTest(defines=defines), self.assertRaises(ValueError):
                b.check_bootstrap_recipe(bad)

    def test_bootstrap_command_substitutes_source_and_output(self):
        recipe = {'file': '/x/kern_sysctl.c', 'output': 'kern_sysctl.o',
                  'arguments': ['clang', '-xc', '/x/kern_sysctl.c', '-o', 'kern_sysctl.o', '-c', '-D', 'RELEASE']}
        command = b.bootstrap_command(recipe, Path('/out/xnu/bsd/kern/source_pthread_bootstrap.c'),
                                      Path('/out/source_pthread_bootstrap.o'))
        self.assertEqual(command, ['clang', '-xc', '/out/xnu/bsd/kern/source_pthread_bootstrap.c',
                                   '-o', '/out/source_pthread_bootstrap.o', '-c', '-D', 'RELEASE'])

    def test_symbol_validation(self):
        definitions = set(b.REQUIRED_DEFS) | {'_extra'}
        b.check_symbols(definitions, {'_pthread_kext_register', '_panic'})
        with self.assertRaises(ValueError):
            b.check_symbols(definitions | {'_pthread_kern'}, {'_pthread_kext_register'})
        with self.assertRaises(ValueError):
            b.check_symbols(definitions | {'_current_uthread'}, {'_pthread_kext_register'})
        with self.assertRaises(ValueError):
            b.check_symbols(definitions - {'_source_pthread_status'}, {'_pthread_kext_register'})
        with self.assertRaises(ValueError):
            b.check_symbols(definitions, {'_panic'})

    def test_archive_members(self):
        self.assertEqual(b.MEMBERS, ('kern_init.o', 'kern_support.o', 'kern_synch.o', 'source_pthread_bootstrap.o'))

    def test_repo_patch_exists(self):
        self.assertTrue(b.PATCH.is_file())


if __name__ == '__main__':
    unittest.main()
