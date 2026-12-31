#!/usr/bin/env python3
"""Assemble marble-firmware.o from pinned ADSP and Adreno 725 firmware inputs."""
import argparse
import hashlib
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from target import BUILD, INPUTS, KERNEL

GPU_PINS = {
    'gmu_gen70000.bin': 'b2d3f0e2a98fd6259ab9ffef16df63265542e6cc9a970d53d476e823d432042a',
    'a730_sqe.fw': '4f8b288f340ff5b4881bed8dfea90bb4a1b967556ca2df6d07f4ed4e4a28d071',
    'a730_zap.mbn': 'fc4f3b1a4fe67a45e51022c43098c4c14922e9963ba4e47b2970001902a806ab',
}
ADSP_SHA256 = '154631d6ba7bc9f80c8197985734b1cc027bc8bd9cf9f5b2a59f9fd5e5c6df0d'
ADSP_SIZE = 22840248


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify(adsp, gpu_dir):
    adsp, gpu_dir = Path(adsp), Path(gpu_dir)
    if not adsp.is_file():
        raise ValueError(f'Missing ADSP firmware: {adsp}')
    if adsp.stat().st_size != ADSP_SIZE or sha256(adsp) != ADSP_SHA256:
        raise ValueError(f'ADSP firmware identity differs: {adsp}')
    paths = {}
    for name, expected in GPU_PINS.items():
        path = gpu_dir / name
        if not path.is_file():
            raise ValueError(f'Missing GPU firmware: {path}')
        if sha256(path) != expected:
            raise ValueError(f'GPU firmware identity differs: {path}')
        paths[name] = path
    return adsp, paths


def assembly(adsp, paths):
    lines = ['.section __DATA_CONST,__const',
             '.p2align 3', '.globl _marble_adsp_firmware_size', '_marble_adsp_firmware_size:',
             f'.quad {Path(adsp).stat().st_size}']
    for name, key in (('gmu', 'gmu_gen70000.bin'), ('sqe', 'a730_sqe.fw'),
                      ('zap', 'a730_zap.mbn')):
        label = f'_marble_{name}_firmware'
        lines += ['', '.p2align 12', f'.globl {label}', f'{label}:',
                  f'.incbin "{paths[key]}"', f'Lend_{name}:',
                  '.p2align 3', f'.globl {label}_size', f'{label}_size:',
                  f'.quad Lend_{name}-{label}']
    return '\n'.join(lines) + '\n'


def build(adsp, gpu_dir, out=None):
    adsp, paths = verify(adsp, gpu_dir)
    out = Path(out or BUILD / 'kernel/marble-firmware.o')
    source = out.with_suffix('.S')
    out.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(assembly(adsp, paths))
    sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'],
                                  text=True).strip()
    subprocess.check_call(['xcrun', 'clang',
                           '-target', f'arm64e-apple-ios{KERNEL["ipsw"]["version"]}',
                           '-isysroot', sdk, '-c', str(source), '-o', str(out)])
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--adsp', type=Path, default=INPUTS / 'firmware/adsp2.mbn')
    parser.add_argument('--gpu-dir', type=Path, default=INPUTS / 'firmware',
                        help='directory holding the pinned gmu, sqe and zap blobs')
    parser.add_argument('--out', type=Path, default=BUILD / 'kernel/marble-firmware.o')
    args = parser.parse_args()
    print(build(args.adsp, args.gpu_dir, args.out))


if __name__ == '__main__':
    main()
