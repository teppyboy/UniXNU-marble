#!/usr/bin/env python3
"""Stage marble firmware sources and connect the local build tools."""

from marble_sources import copy_sources
from marble_workspace import DEVICE, ROOT, WORKSPACE


def link(path, target):
    if path.is_symlink():
        path.unlink()
    path.symlink_to(target.resolve(), target_is_directory=target.is_dir())


def prepare():
    platform = DEVICE / 'firmware'
    tools = WORKSPACE / 'tools/marble-build'
    tree = ROOT / 'firmware/tree'
    copy_sources(platform / 'source', tree)
    for name in ('bin', 'venv'):
        link(platform / name, tools / name)
    link(platform / 'Mu-Silicium', tree)
    for name in ('marble_live.dtb', 'marble_live.dts'):
        link(platform / name, platform / 'inputs' / name)
    return platform


if __name__ == '__main__':
    print(prepare())
