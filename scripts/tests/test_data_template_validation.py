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
