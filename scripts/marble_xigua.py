"""Stage pinned CommCenter, QRTR, and board support sources."""
import hashlib
import os
import shutil
import subprocess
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
        raise ValueError('Set MARBLE_QCOM_BASEBAND to QcomBaseband dd0199c (see README.md)')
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
    manifest = read_json(MANIFEST)
    vendor = out / 'xigua'
    vendor.mkdir(exist_ok=True)
    for name, record in manifest['files'].items():
        origin = qcom if name == 'LICENSE.coachz' else source
        path = origin / record['path']
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != record['sha256']:
            raise ValueError(f'Unexpected or missing input {path}. See README.md')
        shutil.copyfile(path, vendor / name)
    apply_patch(vendor, 'marble-ims-stop.patch')
    bearer = 'XiguaImsDcmBearer.inc'
    if hashlib.sha256((vendor / bearer).read_bytes()).hexdigest() != manifest['files'][bearer]['patched_sha256']:
        raise ValueError('Unexpected staged IMS implementation')
    return vendor


def prepare_bridge(qcom, out):
    # The board still consumes xigua audio/IMS and SM7475 IPA headers.
    stage_xigua(qcom, out)
    source = Path(os.environ.get('MARBLE_SDX70', WORKSPACE / 'work/upstream/QcomSdx70Baseband'))
    # Export the exact fuxi integration revision, independent of checkout state.
    # Keep the upstream relative includes and isolate them from board headers.
    tree = out / 'marble-sdx'
    archive = subprocess.check_output(['git', '-C', source, 'archive', SDX_REVISION,
                                       'commcenter', 'include', 'ims', 'ipa', 'transport'])
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir()
    subprocess.run(['tar', '-xf', '-', '-C', tree], input=archive, check=True)
    staging = tree / 'commcenter'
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
    (tree / 'transport/QcomQrtr.c').rename(tree / 'transport/MarbleSdxQrtr.c')
    return staging / 'coachz_baseband.cpp'
