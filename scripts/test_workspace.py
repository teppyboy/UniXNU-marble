import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class WorkspaceTests(unittest.TestCase):
    def test_workspace_and_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            device = root / 'work/device'
            (device / 'scripts').mkdir(parents=True)
            scripts = Path(__file__).resolve().parent
            for name in ('board.toml', 'profiles'):
                (device / name).symlink_to(scripts.parent / name)
            for name in ('target.py', 'marble_workspace.py'):
                (device / 'scripts' / name).write_bytes((scripts / name).read_bytes())

            def check(workspace, output=None):
                env = os.environ.copy()
                env.pop('MARBLE_OUTPUT', None)
                if output:
                    env['MARBLE_OUTPUT'] = str(output)
                paths = subprocess.check_output([sys.executable, '-B', '-c',
                    'import target; print(target.WORKSPACE); print(target.ROOT)'],
                    cwd=device / 'scripts', env=env, text=True)
                self.assertEqual(paths.splitlines(), [str(workspace), str(output or workspace / 'outputs/UniXNU_marble')])

            check(root)
            common = device / '.git'
            common.mkdir()
            (common / 'marble-workspace').write_text(str(root / 'custom') + '\n')
            check(root / 'custom')
            common.rename(root / 'common')
            admin = root / 'common/worktrees/device'
            admin.mkdir(parents=True)
            (admin / 'commondir').write_text('../..\n')
            common.write_text('gitdir: ../../common/worktrees/device\n')
            check(root / 'custom')
            check(root / 'custom', root / 'out')

    def test_prepare_sources_uses_build(self):
        import prepare_sources
        import target
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, 'mkdir'), \
                patch.object(prepare_sources, 'stage_shared'), patch('builtins.print'), \
                patch.object(prepare_sources, 'stage_shared_stack') as stage:
            for args, expected in (([], target.BUILD / 'sources'), (['--output', tmp], Path(tmp))):
                with patch.object(sys, 'argv', ['prepare_sources', *args]):
                    prepare_sources.main()
                stage.assert_called_with(expected.resolve() / 'stack')
