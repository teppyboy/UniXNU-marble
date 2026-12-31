import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import prepare_firmware


class PrepareFirmwareTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.llvm = self.root / 'llvm/bin'
        self.lld = self.root / 'lld/bin'
        self.llvm.mkdir(parents=True)
        self.lld.mkdir(parents=True)
        for name in ('clang', 'llvm-lib', 'llvm-objcopy', 'llvm-rc'):
            (self.llvm / name).write_text('')
        (self.lld / 'lld-link').write_text('')
        self.enterContext(patch.object(prepare_firmware, 'LLVM_DIRECTORIES', (self.llvm, self.lld)))
        self.enterContext(patch.dict(os.environ, PATH=str(self.root)))

    def test_links_toolchain_into_workspace(self):
        tools = self.root / 'tools/marble-build'
        directory = prepare_firmware.link_tools(tools)
        self.assertEqual(directory, tools / 'bin')
        for name, source in [('clang', self.llvm), ('llvm-lib', self.llvm), ('llvm-objcopy', self.llvm),
                             ('llvm-rc', self.llvm), ('lld-link', self.lld)]:
            self.assertTrue((directory / name).is_symlink())
            self.assertEqual((directory / name).resolve(), (source / name).resolve())

    def test_missing_tool_stops(self):
        (self.llvm / 'llvm-rc').unlink()
        with self.assertRaisesRegex(FileNotFoundError, 'llvm-rc'):
            prepare_firmware.link_tools(self.root / 'tools/marble-build')

    def test_basetools_resumes_partial_build(self):
        tools = self.root / 'BaseTools'
        (tools / 'Source/C/bin').mkdir(parents=True)
        (tools / 'Source/C/bin/GenFw').write_text('')
        with patch.object(prepare_firmware.subprocess, 'run') as run:
            prepare_firmware.build_basetools(tools)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][:3], ['make', '-C', str(tools / 'Source/C')])
