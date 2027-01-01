"""Marble VPU2 video firmware, pinned by manifest and staged into the Data addon."""
import hashlib
import json

from target import DEVICE, INPUTS

PREFIX = 'firmware/qcom/sm7475/marble'
MANIFEST = DEVICE / 'firmware/video/manifest.json'


def _metadata(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError(f'Invalid video firmware metadata: {path}') from exc


def stage(files, root=INPUTS / 'firmware/video', manifest=None):
    if manifest is None:
        manifest = _metadata(MANIFEST)
    for name, spec in manifest['files'].items():
        key = PREFIX + '/' + name
        path = root / name
        data = files[key][1] if key in files and not path.exists() else path.read_bytes()
        if hashlib.sha256(data).hexdigest() != spec['sha256']:
            raise ValueError(f'Video firmware differs from its pinned manifest: {name}')
        files[key] = (0o644, data)
