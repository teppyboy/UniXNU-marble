#!/usr/bin/env python3
"""Stage the pinned kernel reference and system metadata, not the system volumes."""
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from target import BUILD, DEVICE, INPUTS, KERNEL, SDK, SYSTEM, digest

sys.path.insert(0, str(DEVICE / 'shared/source/scripts'))
from unixnu.ipsw import Ipsw, kernelcache


def install(source, dest, pin):
    if dest.exists():
        if not dest.is_file() or digest(dest) != pin:
            raise ValueError(f'Refusing to replace {dest}')
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        candidate = Path(tmp)/dest.name
        shutil.copyfile(source, candidate)
        candidate.chmod(0o600)
        if digest(candidate) != pin:
            raise ValueError(f'Unexpected digest for {source}')
        os.link(candidate, dest)


def main():
    os.umask(0o077)
    BUILD.mkdir(parents=True, exist_ok=True)
    ctx = SimpleNamespace(board=KERNEL, out_root=BUILD/'apple-reference')
    pin = KERNEL['kernel']['prelink']['kernelcache_sha256']
    dest = SDK/'kernelcache.decompressed'
    if not dest.exists():
        source = Ipsw(ctx, KERNEL['ipsw']['url'])
        # Use a fresh cache: the shared decoder may otherwise reuse an old result.
        with tempfile.TemporaryDirectory(dir=BUILD) as tmp:
            source.cache = Path(tmp)
            packed = source.extract('KernelCache')
            if digest(packed) != KERNEL['ipsw']['sha256'][packed.name]:
                raise ValueError('Unexpected kernel archive')
            local = SimpleNamespace(cache=source.cache, read=lambda key: source.extract(key).read_bytes())
            install(kernelcache(ctx, local), dest, pin)
    if digest(dest) != pin:
        raise ValueError(f'Unexpected kernel reference: {dest}')
    spec = {**KERNEL['ipsw'], **SYSTEM}
    root = INPUTS/'system/ipsw'
    if not all((root/name).is_file() for name in SYSTEM['sha256']):
        ctx.board = {'ipsw': spec}
        source = Ipsw(ctx, SYSTEM['url'])
        for key, image in SYSTEM['images'].items():
            if Path(source.member(key)).name.removesuffix('.aea') != Path(image['path']).name:
                raise ValueError(f'Unexpected {key} image')
        for key in ('DeviceTree', 'StaticTrustCache', 'Cryptex1,SystemTrustCache'):
            name = Path(source.member(key)).name
            install(source.extract(key), root/name, SYSTEM['sha256'][name])
    for name, expected in SYSTEM['sha256'].items():
        if digest(root/name) != expected:
            raise ValueError(f'Unexpected system metadata: {name}')
    print('Verified kernel reference', KERNEL['ipsw']['build'], 'and system metadata', SYSTEM['build'])


if __name__ == '__main__':
    main()
