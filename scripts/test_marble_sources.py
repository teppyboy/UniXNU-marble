"""Offline checks for the published marble source inputs."""
import hashlib
import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import replay_marble
from export_component_patches import staged_files
from marble_sources import stage_drivers

ROOT = Path(__file__).resolve().parents[1]


def read(name):
    return json.loads((ROOT / name).read_text())


class SourceTests(unittest.TestCase):
    def test_board_prepares_iris_before_compilation(self):
        import sys
        from unittest.mock import patch

        from marble_board_sources import prepare_board_sources

        with tempfile.TemporaryDirectory() as tmp, patch('subprocess.run') as run:
            prepare_board_sources(Path(tmp))
            run.assert_called_once_with(
                [sys.executable, ROOT / 'shared/sources/QcomIris/tools/fetch-sources.py'],
                check=True)

    def test_components(self):
        sources = read('source_origins.json')['sources']
        manifest = read('patches/components/manifest.json')
        expected = set()
        for record in sources:
            self.assertTrue((ROOT / record['local']).is_dir(), record['name'])
            if not record['local'].startswith('shared/sources/'):
                continue
            name = record['name']
            expected.add(name)
            entry = manifest[name]
            self.assertEqual(entry['base'], record['upstream_commit'])
            self.assertEqual(entry['url'], record['upstream_url'])
            self.assertEqual(entry['source'], record['local'])
            current = hashlib.sha256(staged_files(record['local'])).hexdigest()
            self.assertEqual(current, entry['index_sha256'], f'Regenerate {name} patch')
            path = ROOT / 'patches/components' / (name + '.patch')
            if entry['sha256']:
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), entry['sha256'])
            else:
                self.assertFalse(path.exists())
        self.assertEqual(set(manifest), expected)

    def test_geni_spi_staged_at_catalog_path(self):
        catalog = tomllib.loads((ROOT / 'shared/source/components.toml').read_text())
        spi = next(c for c in catalog['component'] if c['id'] == 'QcomGeniSpi')
        with tempfile.TemporaryDirectory() as temp:
            stage_drivers(Path(temp))
            for name in spi['source_files'] + ['GeniSpi.h', 'SmmuBypass.h']:
                self.assertEqual((Path(temp) / spi['path'] / name).read_bytes(),
                                 (ROOT / 'shared/sources/QcomGeniSpi' / name).read_bytes())

    def test_series(self):
        series = ROOT / 'patches/xnu/series'
        paths = [(series.parent / line).resolve() for line in series.read_text().splitlines()]
        self.assertTrue(paths)
        self.assertEqual(len(set(paths)), len(paths))
        for path in paths:
            self.assertTrue(path.is_relative_to(ROOT) and path.is_file(), path)

    def test_startup_series(self):
        directory = ROOT / 'patches/xnu-12377'
        paths = replay_marble.startup_patches()
        names = [Path(path).name for path in paths]
        self.assertTrue(names)
        self.assertEqual(len(set(paths)), len(paths))
        self.assertEqual(set(names) | {'marble-startup.patch'},
                         {path.name for path in directory.glob('*.patch')})
        text = ''
        for path in paths:
            patch = ROOT / path
            self.assertTrue(patch.is_file(), path)
            text += patch.read_text()
        for banned in ('native_root_block_authorized', 'native_marble_bindfs_allowed',
                       'BINDFS_ENTITLEMENT', 'bsd/miscfs/bindfs/',
                       'native_marble_cellular_text_fixup', 'cs_text_fixup'):
            self.assertNotIn(banned, text)

    def test_board_patches(self):
        paths = replay_marble.board_patches()
        self.assertEqual(len(set(paths)), len(paths))
        for path in paths:
            self.assertTrue((ROOT / path).is_file(), path)
        bindfs_patch = 'patches/xnu-11417/marble-bindfs-lowerrootvp.patch'
        text = ''.join((ROOT / path).read_text() for path in paths if path != bindfs_patch)
        for banned in ('mac_system_check_sysctlbyname', 'native_root_block_authorized',
                       'native_marble_bindfs_allowed', 'BINDFS_ENTITLEMENT',
                       'appsync', 'native_metal_cache_path',
                       'native_marble_cellular_text_fixup', 'cs_text_fixup',
                       'vt_kobj_grant', 'owner-dataprotect',
                       'native_marble_ui_dyld_policy', 'skip-launch-constraints'):
            self.assertNotIn(banned, text)
        bindfs_text = (ROOT / bindfs_patch).read_text()
        self.assertIn('+	if (!is_boot_mount && !IOCurrentTaskHasEntitlement(BINDFS_ENTITLEMENT)) {', bindfs_text)
        for banned in ('native_marble_bindfs_allowed', 'native_root_block_authorized',
                       'boot_thr == THREAD_NULL', 'THREAD_NULL ||'):
            self.assertNotIn(banned, bindfs_text)
        for required in ('patches/xnu-11417/native-rtc.patch',
                         'patches/xnu-11417/marble-retained-sleep.patch',
                         'patches/xnu-11417/native-pac-el0.patch',
                         'patches/xnu-11417/sheng-cpu-idle.patch',
                         'patches/xnu-11417/marble-bindfs-lowerrootvp.patch'):
            self.assertIn(required, paths)
        trust = 'patches/xnu-11417/gpu-trust-cache.patch'
        self.assertEqual([path for path in paths
                          if 'allow_engineering_caches' in (ROOT / path).read_text()], [trust])
        self.assertEqual([line for line in (ROOT / trust).read_text().splitlines()
                          if line.startswith('+#')],
                         ['+#if TRUST_CACHE_INCLUDE_INTERNAL_CODE || defined(ARM64_BOARD_CONFIG_BCM2837)'])

    def test_feeds(self):
        for source in tomllib.loads((ROOT / 'feeds.toml').read_text())['source']:
            self.assertTrue((ROOT / source['local']).is_dir(), source)


if __name__ == '__main__':
    unittest.main()
