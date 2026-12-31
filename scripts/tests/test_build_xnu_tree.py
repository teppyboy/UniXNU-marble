import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_xnu_tree as tree


class Dependencies(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def depfile(self, text):
        path = self.root/'unit.d'
        path.write_text(text)
        return path

    def test_reads_continued_prerequisites(self):
        path = self.depfile('unit.o: \\\n  /a/one.c \\\n  /b/two.h\n')
        self.assertEqual(tree.dependencies(path), [Path('/a/one.c'), Path('/b/two.h')])

    def test_stops_at_trailing_empty_rules(self):
        path = self.depfile('unit.o: \\\n  /a/one.c\nmeta_features.h:\nconfig_macf.h:\n')
        self.assertEqual(tree.dependencies(path), [Path('/a/one.c')])

    def test_empty_depfile_has_no_prerequisites(self):
        self.assertEqual(tree.dependencies(self.depfile('')), [])


class RecordedRoots(unittest.TestCase):
    def test_splits_source_and_object_roots(self):
        tokens = {'/w/src/bsd/kern/x.c', '/w/obj/RELEASE_ARM64_BCM2837/bsd/RELEASE/x.o',
                  '/Applications/Xcode.app/Contents/Developer/Toolchains/x'}
        self.assertEqual(tree.recorded_roots(tokens), {'src': '/w/src/', 'obj': '/w/obj/'})

    def test_rejects_two_work_directories(self):
        tokens = {'/a/src/x.c', '/b/src/y.c'}
        with self.assertRaises(ValueError):
            tree.recorded_roots(tokens)


class StaleUnits(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.recorded = self.root/'work/src'
        self.seed_src = self.root/'seed/src'
        self.source = self.root/'replay'
        self.obj = self.root/'work/obj'
        for base in (self.recorded, self.seed_src, self.source):
            (base/'bsd').mkdir(parents=True)
        self.obj.mkdir(parents=True)

    def unit(self, name, dep_text):
        (self.seed_src/'bsd'/name).write_text(dep_text)
        (self.source/'bsd'/name).write_text(dep_text)
        stem = name.rsplit('.', 1)[0]
        (self.obj/f'{stem}.o').touch()
        (self.obj/f'{stem}.d').write_text(
            f'{stem}.o: \\\n  {self.recorded}/bsd/{name}\n')

    def test_identical_source_is_reused(self):
        self.unit('same.c', 'x')
        self.assertEqual(tree.stale_units(self.obj, self.seed_src, self.source, self.recorded), set())

    def test_changed_source_is_rebuilt(self):
        self.unit('same.c', 'x')
        self.unit('changed.c', 'x')
        (self.source/'bsd'/'changed.c').write_text('y')
        stale = tree.stale_units(self.obj, self.seed_src, self.source, self.recorded)
        self.assertEqual([path.name for path in stale], ['changed.o'])

    def test_missing_dependency_is_rebuilt(self):
        self.unit('gone.c', 'x')
        (self.source/'bsd'/'gone.c').unlink()
        stale = tree.stale_units(self.obj, self.seed_src, self.source, self.recorded)
        self.assertEqual([path.name for path in stale], ['gone.o'])

    def record(self, stem, args):
        (self.obj/f'{stem}.o.json').write_text(json.dumps({'arguments': args}))

    def test_changed_compile_flag_is_rebuilt(self):
        self.unit('same.c', 'x')
        source = self.recorded/'bsd/same.c'
        self.record('same', ['clang', '-c', str(source)])
        expected = {self.obj/'same.o': ['clang', '-DXNU_ARMCPU=1', '-c', str(self.source/'bsd/same.c')]}
        stale = tree.stale_units(self.obj, self.seed_src, self.source, self.recorded,
                                 expected=expected)
        self.assertEqual([path.name for path in stale], ['same.o'])

    def test_same_arguments_under_new_root_are_reused(self):
        self.unit('same.c', 'x')
        self.record('same', ['clang', '-DXNU_ARMCPU=1', '-c', str(self.recorded/'bsd/same.c')])
        expected = {self.obj/'same.o': ['clang', '-DXNU_ARMCPU=1', '-c', str(self.source/'bsd/same.c')]}
        self.assertEqual(tree.stale_units(self.obj, self.seed_src, self.source, self.recorded,
                                          expected=expected), set())

    def test_source_testing_a_switch_is_rebuilt(self):
        self.unit('same.c', '#if XNU_ARMCPU\n#endif\n')
        self.record('same', ['clang', '-c', str(self.recorded/'bsd/same.c')])
        expected = {self.obj/'same.o': ['clang', '-c', str(self.source/'bsd/same.c')]}
        switches = {'cflags': (), 'objects': {}, 'archives': ()}
        stale = tree.stale_units(self.obj, self.seed_src, self.source, self.recorded,
                                 expected=expected, switches=switches)
        self.assertEqual([path.name for path in stale], ['same.o'])


class SwitchSettings(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def config(self, text):
        path = self.root/'marble_defconfig'
        path.write_text(text)
        return path

    def test_board_defconfig_derives_flags_and_archives(self):
        switches = tree.switch_settings()
        self.assertIn('-DXNU_ARMCPU=1', switches['cflags'])
        self.assertIn('-DXNU_ARM_DT_PLATFORM=1', switches['cflags'])
        self.assertEqual(switches['objects']['start.o']['SFLAGS_ADD'],
                         '-DXNU_NATIVE_ARCH_TIMER=1')
        self.assertEqual(switches['objects']['prng_random.o']['CFLAGS_ADD'],
                         '-UXNU_SOURCE_CORECRYPTO14')
        self.assertIn('armcpu', switches['archives'])
        self.assertIn('armdt-platform', switches['archives'])
        self.assertIn('pthread', switches['archives'])
        self.assertNotIn('corecrypto', switches['archives'])

    def test_source_bootstrap_links_source_corecrypto(self):
        path = self.config('CONFIG_XNU_SOURCE_CORECRYPTO14=y\nCONFIG_XNU_CRYPTO_BOOTSTRAP="source"\n')
        self.assertIn('corecrypto', tree.switch_settings(path)['archives'])

    def test_unknown_switch_fails(self):
        path = self.config('CONFIG_XNU_ARMCPU=y\nCONFIG_XNU_NEW_THING=y\n')
        with self.assertRaises(ValueError):
            tree.switch_settings(path)

    def test_switch_dependencies_are_checked(self):
        path = self.config('CONFIG_XNU_NATIVE_ARCH_TIMER=y\n')
        with self.assertRaises(ValueError):
            tree.switch_settings(path)


class LinkArchives(unittest.TestCase):
    def test_board_families_are_listed(self):
        for family in ('marble-gpu', 'marble-boot', 'marble-storage', 'armcpu', 'armdt-platform'):
            self.assertIn(family, tree.ARCHIVES)


if __name__ == '__main__':
    unittest.main()
