import subprocess
import tempfile
import unittest
from pathlib import Path

import build_firmware
import build_pac_uefi


class ApplyPatchTests(unittest.TestCase):
    def test_patch_inside_git_checkout(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repo = root / 'repo'
        stage = repo / 'stage'
        stage.mkdir(parents=True)
        (stage / 'file.txt').write_text('before\n')
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        patch = root / 'change.patch'
        patch.write_text('--- a/file.txt\n+++ b/file.txt\n@@ -1 +1 @@\n-before\n+after\n')
        build_firmware.apply_patch(stage, patch)
        self.assertEqual((stage / 'file.txt').read_text(), 'after\n')


class ConfigureConfTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tools = self.root / 'tree/Mu_Basecore/BaseTools'
        conf = self.tools / 'Conf'
        conf.mkdir(parents=True)
        (conf / 'tools_def.template').write_text(
            '*_CLANGPDB_AARCH64_ASM_FLAGS = -m64\r\n'
            'RELEASE_CLANGPDB_AARCH64_CC_FLAGS = -Oz -Werror\r\n'
            'DEBUG_CLANGPDB_AARCH64_CC_FLAGS = -Oz -gcodeview\r\n', newline='')
        for name in ('target', 'build_rule'):
            (conf / (name + '.template')).write_text('')
        self.out = self.root / 'out'

    def test_prefix_maps_are_pinned_for_every_profile(self):
        roots = [(self.root / 'tree', 'Mu-Silicium')]
        conf = build_pac_uefi.configure_conf(self.out, self.tools, roots)
        lines = (conf / 'tools_def.txt').read_text().splitlines()
        flag = f'-ffile-prefix-map={self.root}/tree=Mu-Silicium'
        for line in lines:
            if line.startswith(('RELEASE_', 'DEBUG_')):
                self.assertTrue(line.endswith(' ' + flag), line)
            else:
                self.assertNotIn('-ffile-prefix-map', line)

    def test_reconfiguration_replaces_previous_maps(self):
        build_pac_uefi.configure_conf(self.out, self.tools, [(self.root / 'tree', 'old')])
        conf = build_pac_uefi.configure_conf(self.out, self.tools, [(self.root / 'tree', 'new')])
        text = (conf / 'tools_def.txt').read_text()
        self.assertNotIn('=old', text)
        self.assertEqual(text.count('-ffile-prefix-map'), 2)

    def test_longest_root_first(self):
        roots = build_pac_uefi.source_roots(self.out, self.root / 'firmware', self.out / 'stack')
        lengths = [len(str(root)) for root, _ in roots]
        self.assertEqual(lengths, sorted(lengths, reverse=True))
        self.assertLess([token for _, token in roots].index('firmware-stack'),
                        [token for _, token in roots].index('build'))


class VolumeDefinesTests(unittest.TestCase):
    def test_defines_follow_the_board_configuration(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = root / 'Resources/Configs'
        config.mkdir(parents=True)
        (config / 'marble.toml').write_text('[uefi_fd]\nbase = 0xA7100000\nsize = 0x300000\n')
        self.assertEqual(build_pac_uefi.volume_defines(root),
                         ['-D', 'FD_BASE=0xa7100000', '-D', 'FD_SIZE=0x300000', '-D', 'FD_BLOCKS=0x300',
                          '-D', 'DEVICE_MODEL=0', '-D', 'ENABLE_SECUREBOOT=0'])

    def test_unaligned_size_is_rejected(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = root / 'Resources/Configs'
        config.mkdir(parents=True)
        (config / 'marble.toml').write_text('[uefi_fd]\nbase = 0xA7100000\nsize = 0x300800\n')
        with self.assertRaisesRegex(ValueError, '4 KiB blocks'):
            build_pac_uefi.volume_defines(root)
