import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import generate_board_exports as exports

FAKE_NM = '''import json, sys
from pathlib import Path
mapping = json.loads(Path(sys.argv[1]).read_text())
calls = Path(sys.argv[1] + '.calls')
with calls.open('a') as log:
    log.write(str(len(sys.argv) - 2) + '\\n')
for arg in sys.argv[2:]:
    for symbol in mapping.get(Path(arg).name, []):
        print(symbol)
'''


class BoardExports(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.obj = self.root/'obj'
        self.obj.mkdir()
        self.out = self.root/'board-release.exports'
        self.fake = self.root/'nm.py'
        self.fake.write_text(FAKE_NM)
        self.mapping = self.root/'map.json'
        self.mapping.write_text(json.dumps({}))

    def run_generate(self, objects, symbols, aliases=(), wanted=(), extra=()):
        (self.obj/'link.filelist').write_text('\n'.join(objects) + '\n')
        (self.obj/'all-alias.exp').write_text('\n'.join(aliases) + '\n')
        (self.obj/'all-kpi.exp').write_text('\n'.join(wanted) + '\n')
        self.mapping.write_text(json.dumps(symbols))
        return exports.generate(self.obj, self.out, extra,
                                (sys.executable, str(self.fake), str(self.mapping)))

    def test_filters_aliases_and_wildcards(self):
        wanted, kept = self.run_generate(
            ['a.o', 'b.o'],
            {'a.o': ['_impl', '_prefix_one'], 'b.o': ['_other', 'plain', '_with space'],
             'version.o': [], 'lastkerneldataconst.o': [], 'lastkernelconstructor.o': []},
            aliases=['_impl _alias', '_alias _alias2', '_absent _never', 'bad line extra'],
            wanted=['', '# comment', '_impl', '_alias', '_alias2', '_absent', '_prefix_*', '_other'])
        self.assertEqual((wanted, kept), (6, 5))
        self.assertEqual(self.out.read_text(),
                         '_impl\n_alias\n_alias2\n_prefix_*\n_other\n')

    def test_batches_objects_and_includes_extra(self):
        objects = [f'o{i}.o' for i in range(81)]
        symbols = {name: [f'_s{i}'] for i, name in enumerate(objects)}
        symbols['version.o'] = ['_version']
        symbols['extra.o'] = ['_extra']
        wanted = [f'_s{i}' for i in range(81)] + ['_version', '_extra']
        self.run_generate(objects, symbols, wanted=wanted, extra=[self.obj/'extra.o'])
        calls = (self.root/'map.json.calls').read_text().splitlines()
        self.assertEqual(calls, ['80', '5'])
        self.assertEqual(len(self.out.read_text().splitlines()), 83)

    def test_main_defaults_match_consumer(self):
        sdk = self.root/'sdk'
        xnu = self.root/'xnu-16k'
        obj = xnu/'obj/RELEASE_ARM64_BCM2837'
        obj.mkdir(parents=True)
        (obj/'link.filelist').write_text('a.o\n')
        (obj/'all-alias.exp').write_text('')
        (obj/'all-kpi.exp').write_text('_a\n')
        result = subprocess.CompletedProcess([], 0, stdout='_a\n')
        with patch.object(exports, 'SDK', sdk), patch.object(exports, 'XNU_16K_DIR', xnu), \
                patch.object(exports.subprocess, 'run', return_value=result) as run:
            exports.main([])
        self.assertEqual((sdk/'board-release.exports').read_text(), '_a\n')
        self.assertEqual(run.call_args.args[0][:3], ['xcrun', 'nm', '-gUj'])
        self.assertIn(str(obj/'version.o'), run.call_args.args[0])


if __name__ == '__main__':
    unittest.main()
