"""Stage pinned CommCenter, QRTR, and board support sources."""
import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from marble_workspace import DEVICE as ROOT
from marble_workspace import WORKSPACE, read_json

MANIFEST = ROOT / 'package/xigua/UPSTREAM.json'
PATCHES = ROOT / 'patches/modem'
SDX_REVISION = 'e177c44b1c79b9c2d82dd8776ed8acca91cc8973'


def qcom_source():
    path = Path(os.environ.get('MARBLE_QCOM_BASEBAND',
                               WORKSPACE / 'work/upstream/QcomBaseband-marble')).resolve()
    if not (path / 'baseband/QcomBaseband.h').is_file():
        raise ValueError(
            f'Missing QcomBaseband input {path / "baseband/QcomBaseband.h"}. '
            'Set MARBLE_QCOM_BASEBAND to QcomBaseband dd0199c (see README.md)')
    return path


def apply_patch(directory, patch, *options):
    # "git apply" otherwise scopes paths to the enclosing checkout and may
    # silently skip every hunk when TMPDIR is under the board repository.
    env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(directory.resolve().parent))
    for name in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE'):
        env.pop(name, None)
    subprocess.run(['git', 'apply', '--whitespace=error', *options, str(PATCHES / patch)],
                   cwd=directory, check=True, env=env)


def stage_xigua(qcom, out):
    """Check every imported file before applying the board-local IMS change."""
    source = Path(os.environ.get('MARBLE_XIGUA', WORKSPACE / 'work/upstream/unixnu-xigua'))
    if not source.is_dir():
        raise ValueError(
            f'Missing unixnu-xigua directory {source}. '
            'Set MARBLE_XIGUA to unixnu-xigua cba129f3 (see README.md)')
    manifest = read_json(MANIFEST)
    vendor = out / 'xigua'
    with tempfile.TemporaryDirectory(prefix='xigua-stage-', dir=out) as td:
        staged = Path(td) / 'xigua'
        staged.mkdir()
        for name, record in manifest['files'].items():
            origin = qcom if name == 'LICENSE.coachz' else source
            path = origin / record['path']
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != record['sha256']:
                raise ValueError(
                    f'Unexpected or missing input {path}. '
                    'Set MARBLE_XIGUA to unixnu-xigua cba129f3 (see README.md)')
            shutil.copyfile(path, staged / name)
        apply_patch(staged, 'marble-ims-stop.patch')
        bearer = 'XiguaImsDcmBearer.inc'
        if hashlib.sha256((staged / bearer).read_bytes()).hexdigest() != manifest['files'][bearer]['patched_sha256']:
            raise ValueError('Unexpected staged IMS implementation')
        if vendor.exists():
            shutil.rmtree(vendor)
        os.replace(staged, vendor)
    return vendor


def prepare_bridge(qcom, out):
    # The board still consumes xigua audio/IMS and SM7475 IPA headers.
    source = Path(os.environ.get('MARBLE_SDX70', WORKSPACE / 'work/upstream/QcomSdx70Baseband'))
    if not (source / '.git').exists():
        raise ValueError(
            f'Missing QcomSdx70Baseband git repository {source}. '
            f'Set MARBLE_SDX70 to a repo containing {SDX_REVISION} (see README.md)')
    try:
        archive = subprocess.check_output(
            ['git', '-C', source, 'archive', SDX_REVISION,
             'commcenter', 'include', 'ims', 'ipa', 'transport'],
            stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors='replace').strip()
        raise ValueError(
            f'QcomSdx70Baseband at {source} is missing revision {SDX_REVISION}: {detail}') from exc
    stage_xigua(qcom, out)
    # Export the exact fuxi integration revision, independent of checkout state.
    # Keep the upstream relative includes and isolate them from board headers.
    tree = out / 'marble-sdx'
    with tempfile.TemporaryDirectory(prefix='sdx-stage-', dir=out) as td:
        staged = Path(td) / 'marble-sdx'
        staged.mkdir()
        subprocess.run(['tar', '-xf', '-', '-C', staged], input=archive, check=True)
        staging = staged / 'commcenter'
        apply_patch(staging, 'marble-sdx-board.patch')
        apply_patch(staging, 'marble-nas-completion.patch')
        apply_patch(staging, 'marble-lte-voice.patch')
        apply_patch(staging, 'marble-wan-batch.patch')
        apply_patch(staging, 'marble-wda.patch')
        apply_patch(staging, 'marble-wan-dispatch.patch')
        apply_patch(staging, 'marble-qmap5.patch')
        apply_patch(staging, 'marble-pdp-chain.patch')
        apply_patch(staging, 'marble-rx-checksum.patch')
        apply_patch(staging, 'marble-pdp-buffers.patch')
        apply_patch(staging, 'marble-pdp-rx-list.patch')
        apply_patch(staging, 'marble-wds-reject.patch')
        apply_patch(staging, 'marble-wds-monitor.patch')
        apply_patch(staging, 'marble-wds-publication.patch')
        apply_patch(staging, 'marble-nas-selection.patch')
        # Avoid colliding with the board QRTR object used by other processors.
        (staged / 'transport/QcomQrtr.c').rename(staged / 'transport/MarbleSdxQrtr.c')
        if tree.exists():
            shutil.rmtree(tree)
        os.replace(staged, tree)
    return tree / 'commcenter' / 'coachz_baseband.cpp'
