import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import data_template as template


class TemplateValidation(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name) / 'var'
        self.root.mkdir()
        self.manifest = self.root.parent / 'manifest'
        self.volume = Mock()
        self.volume.lookup.return_value = 'var'
        self.volume.children = {'var': {'root': 'root', 'mobile': 'mobile'}}
        for home in ('root', 'mobile'):
            self.volume.children[home] = {'Library': home + 'lib'}
            self.volume.children[home + 'lib'] = {'Preferences': home + 'prefs'}
            self.volume.children[home + 'prefs'] = {}
        self.owners: dict[str, tuple[int, int, int]] = dict.fromkeys(self.volume.children, (0o40755, 0, 0))
        self.owners['mobile'] = (0o40711, 501, 501)
        self.volume.owner.side_effect = self.owners.__getitem__
        self.volume.read.return_value = b'file'

    def extract(self):
        with patch.object(template.apfs, 'Image'), patch.object(template, 'Volume', return_value=self.volume):
            template.extract('synthetic', self.root, self.manifest)

    def test_valid_template(self):
        self.extract()
        self.assertIn('100644\t501\t501\tmobile/Library/Preferences/backboardd.plist\n',
                      self.manifest.read_text())

    def test_changed_root(self):
        for owner in ((0o40700, 0, 0), (0o40755, 1, 0), (0o40755, 0, 1), (0o100755, 0, 0)):
            self.owners['var'] = owner
            with self.subTest(owner=owner), self.assertRaisesRegex(ValueError, 'private/var'):
                self.extract()
            self.assertFalse(list(self.root.iterdir()))

    def test_invalid_component(self):
        self.owners['file'] = (0o100644, 0, 0)
        children = self.volume.children['var']
        for name in ('', '.', '..', '../outside', 'a\tb', 'a\nb', 'a\0b'):
            self.volume.children['var'] = {name: 'file', **children}
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'name'):
                self.extract()
            self.assertFalse((self.root.parent / 'outside').exists())

    def test_unresolved_path(self):
        with patch.object(template.os, 'listdir', return_value=[]), self.assertRaises(ValueError):
            self.extract()
        self.assertFalse(self.manifest.exists())

    def test_preferences_link_is_not_followed(self):
        self.volume.children['rootprefs']['backboardd.plist'] = 'link'
        self.owners['link'] = (0o120777, 0, 0)
        outside = self.root.parent / 'outside'
        self.volume.xattr.return_value = bytes(outside)
        with self.assertRaises(ValueError):
            self.extract()
        self.assertFalse(outside.exists())

    def test_placeholder_bundle_containers_are_skipped_only_without_executable(self):
        import plistlib
        self.volume.children['var']['containers'] = 'containers'
        self.volume.children['containers'] = {'Bundle': 'bundle'}
        self.volume.children['bundle'] = {'Application': 'apps'}
        self.volume.children['apps'] = {
            'PLACEHOLDER-UUID': 'ph_uuid',
            'REAL-UUID': 'real_uuid',
            '.jbroot-0123456789ABCDEF': 'jbroot',
        }
        self.volume.children['ph_uuid'] = {'Music.app': 'ph_app'}
        self.volume.children['ph_app'] = {'PlaceholderEntitlements.plist': 'ph_ent', 'Info.plist': 'ph_info'}
        self.volume.children['real_uuid'] = {'Sample.app': 'real_app'}
        self.volume.children['real_app'] = {'PlaceholderEntitlements.plist': 'real_ent', 'Info.plist': 'real_info', 'SampleBin': 'real_bin'}
        self.volume.children['jbroot'] = {'usr': 'jb_usr'}
        self.volume.children['jb_usr'] = {}
        for k in ('containers', 'bundle', 'apps', 'ph_uuid', 'ph_app', 'real_uuid', 'real_app', 'jbroot', 'jb_usr'):
            self.owners[k] = (0o40755, 33, 33)
        for k in ('ph_ent', 'ph_info', 'real_ent', 'real_info', 'real_bin'):
            self.owners[k] = (0o100644, 33, 33)
        info_map = {
            'ph_info': plistlib.dumps({'CFBundleExecutable': 'Music'}),
            'real_info': plistlib.dumps({'CFBundleExecutable': 'SampleBin'}),
        }
        self.volume.read.side_effect = lambda oid: info_map.get(oid, b'file')
        self.extract()
        apps_dir = self.root / 'containers/Bundle/Application'
        self.assertFalse((apps_dir / 'PLACEHOLDER-UUID').exists())
        self.assertTrue((apps_dir / 'REAL-UUID/Sample.app/SampleBin').is_file())
        self.assertTrue((apps_dir / '.jbroot-0123456789ABCDEF').is_dir())
        manifest = self.manifest.read_text()
        self.assertNotIn('PLACEHOLDER-UUID', manifest)
        self.assertIn('REAL-UUID/Sample.app/SampleBin', manifest)
        self.assertIn('.jbroot-0123456789ABCDEF', manifest)
