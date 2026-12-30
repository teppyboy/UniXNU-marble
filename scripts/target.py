"""One board, one installed system and one development image."""
import hashlib
import json
import os
import tomllib

import marble_workspace
from marble_workspace import DEVICE, ROOT, read_json

BUILD = marble_workspace.BUILD
WORKSPACE = marble_workspace.WORKSPACE

INPUTS = ROOT / 'inputs'
OUTPUT = ROOT / 'development'
SDK = INPUTS / 'sdk'
PROFILE = DEVICE / 'profiles/os/kernel'
BOARD = tomllib.loads((DEVICE / 'board.toml').read_text())
PAGE_SIZE = int(os.environ.get('UNIXNU_PAGE_SIZE') or BOARD.get('arch', {}).get('page_size', 16384))
if PAGE_SIZE != 16384:
    raise ValueError(f'Only 16384-byte PAGE_SIZE is supported (got {PAGE_SIZE})')
XNU_16K_DIR = BUILD / 'xnu-16k'
STORAGE = DEVICE / 'profiles/storage.json'
SYSTEM = read_json(DEVICE / 'profiles/system.json')
KERNEL = tomllib.loads((PROFILE / 'profile.toml').read_text())
DEPLOYMENT_TARGET = KERNEL['ipsw']['version']
IOS_TARGET = 'arm64e-apple-ios' + DEPLOYMENT_TARGET
OS_VOLUME = INPUTS / 'system/os'
DYLD_CACHE = INPUTS / 'system/cryptex/System/Library/Caches/com.apple.dyld'
IMAGE = 'marble.img'


def boot_runtime_script(sdk=SDK):
    script = sdk / 'tree/scripts/build-boot-runtime.py'
    return script if script.is_file() else DEVICE / 'shared/source/scripts/build-boot-runtime.py'


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + '\n')


def storage():
    board = read_json(INPUTS / 'board.json')
    spec = read_json(STORAGE)
    if (board['storage_profile_sha256'] != digest(STORAGE)
            or board['data_logical_bytes'] != spec['data_logical_bytes']
            or board['data_uuid'].upper() != spec['data_volume_uuid'].upper()):
        raise ValueError('Data identity differs from the installed storage profile')
    return spec
