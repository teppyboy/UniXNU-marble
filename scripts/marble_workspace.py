"""Resolve local build paths without loading board configuration."""
import json
import os
from pathlib import Path

DEVICE = Path(__file__).resolve().parents[1]


def read_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError) as error:
        raise RuntimeError(f'{path}: cannot read JSON: {error}') from error


def workspace(device):
    git = device / '.git'
    if git.is_file():
        pointer = git.read_text().strip()
        if not pointer.startswith('gitdir: '):
            raise ValueError(f'Invalid gitdir pointer: {git}')
        git = device / pointer.removeprefix('gitdir: ')
        common = git / 'commondir'
        if common.is_file():
            git = (git / common.read_text().strip()).resolve()
    marker = git / 'marble-workspace'
    if marker.is_file():
        value = marker.read_text().strip()
        if value:
            return Path(value).expanduser().resolve()
    return device.parents[1]


WORKSPACE = workspace(DEVICE)
ROOT = Path(os.environ.get('MARBLE_OUTPUT', WORKSPACE / 'outputs/UniXNU_marble')).resolve()
BUILD = ROOT / 'build'

if __name__ == '__main__':
    print(WORKSPACE)
