"""Build the shared marble firmware with the DarwinBoot handoff."""
import subprocess
import sys
from pathlib import Path

from build_pac_uefi import DEVICE, build_applications, build_firmware_volume
from marble_sources import stage_shared, stage_shared_build


def apply_patch(directory, patch):
    # git apply resolves paths against the enclosing repository and skips all
    # files without an error when the staging tree is nested inside one.
    subprocess.run(['patch', '-s', '-p1', '-i', str(patch)], cwd=directory, check=True)


def build(out):
    stack = stage_shared_build(out / 'firmware-stack')
    apply_patch(stack, DEVICE / 'patches/UniXNU/apple-boot-splash.patch')
    loader = stage_shared('DarwinBoot', stack / 'drivers/DarwinBoot')
    apply_patch(loader, DEVICE / 'patches/DarwinBoot/board.patch')
    apply_patch(loader, DEVICE / 'patches/DarwinBoot/apple-boot-splash.patch')
    binaries = build_applications(out, DEVICE / 'firmware', stack)
    build_firmware_volume(out, DEVICE / 'firmware', stack)
    return binaries


if __name__ == '__main__':
    print(build(Path(sys.argv[1]).resolve()))
