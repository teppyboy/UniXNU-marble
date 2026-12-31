import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import marble_necp as necp


class NetworkCore(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.xnu = root / 'xnu'
        self.obj = self.xnu / 'obj/RELEASE_ARM64_BCM2837'
        (self.obj / 'bsd/RELEASE').mkdir(parents=True)
        self.archive = self.obj / 'mach.release.bcm2837.link/mach.release.bcm2837.a'
        self.archive.parent.mkdir()
        self.source = self.xnu / 'source/bsd/net/necp.c'
        self.source.parent.mkdir(parents=True)
        self.source.write_text('old\n')
        self.patch_file = root / 'patches/network/necp-signing-id.patch'
        self.patch_file.parent.mkdir(parents=True)
        self.patch_file.write_text('--- a/necp.c\n+++ b/necp.c\n@@ -1 +1 @@\n-old\n+new\n')
        (self.obj / 'nonlto.o').write_bytes(b'nonlto')
        self.record = self.obj / 'bsd/RELEASE/necp.o.json'
        self.record.write_text(json.dumps({
            'directory': str(self.obj / 'bsd/RELEASE'),
            'file': str(self.source),
            'output': 'old.o',
            'arguments': [sys.executable, '-c', 'pass', str(self.source), '-o', 'old.o'],
        }))
        (self.obj / 'ltolink.filelist').write_text(str(self.record.with_suffix('')) + '\n')
        self.new_obj = root / 'new.o'
        subprocess.run(['cc', '-x', 'c', '-c', '-', '-o', str(self.new_obj)],
                       input=b'int new_lto;\n', check=True)
        for member, symbol in (('justlto.o', 'old_lto'), ('other.o', 'other')):
            subprocess.run(['cc', '-x', 'c', '-c', '-', '-o', str(root / member)],
                           input=f'int {symbol};\n'.encode(), check=True)
        subprocess.run(['xcrun', 'ar', 'rcs', self.archive, str(root / 'justlto.o'), str(root / 'other.o')],
                       check=True)
        self.out = root / 'build'
        self.enterContext(patch.object(necp, 'XNU_16K_DIR', self.xnu))
        self.enterContext(patch.object(necp, 'DEVICE', root))
        self.enterContext(patch.object(necp, 'BUILD', self.out))

    def test_replaces_lto_member(self):
        real = subprocess.run

        def run(command, **kwargs):
            if command[0] == 'xcrun' and 'clang++' in command:
                lto = next(a.rsplit(',', 1)[1] for a in command if a.startswith('-Wl,-object_path_lto,'))
                Path(lto).write_bytes(self.new_obj.read_bytes())
                return subprocess.CompletedProcess(command, 0)
            return real(command, **kwargs)

        with patch.object(necp.subprocess, 'run', side_effect=run):
            core = necp.network_core(self.archive)
        self.assertEqual(core, self.out / 'network-core' / self.archive.name)
        self.assertEqual(necp.archive_members(core), ['justlto.o', 'other.o'])
        extracted = subprocess.check_output(['xcrun', 'ar', 'p', core, 'justlto.o'])
        self.assertEqual(extracted, self.new_obj.read_bytes())

    def test_requires_pre_lto_archive(self):
        archive = self.archive.parent / 'native.a'
        subprocess.run(['xcrun', 'ar', 'rcs', archive, str(self.new_obj)], check=True)
        with self.assertRaisesRegex(ValueError, 'PRE_LTO'):
            necp.network_core(archive)


if __name__ == '__main__':
    unittest.main()
