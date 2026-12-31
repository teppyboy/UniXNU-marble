#!/usr/bin/env python3
"""Stage marble firmware sources and connect the local build tools."""
import shutil
import subprocess
import sys
from pathlib import Path

from marble_sources import copy_sources
from marble_workspace import DEVICE, ROOT, WORKSPACE

TOOLS = ('clang', 'lld-link', 'llvm-lib', 'llvm-objcopy', 'llvm-rc')
LLVM_DIRECTORIES = (Path('/opt/homebrew/opt/llvm/bin'), Path('/opt/homebrew/opt/lld/bin'))


def link(path, target):
    if path.is_symlink():
        path.unlink()
    path.symlink_to(target.resolve(), target_is_directory=target.is_dir())


def find_tool(name):
    for directory in LLVM_DIRECTORIES:
        if (directory / name).is_file():
            return directory / name
    path = shutil.which(name)
    if path is None:
        raise FileNotFoundError(f'{name}: expected in Homebrew LLVM or PATH')
    return Path(path)


def link_tools(tools):
    directory = tools / 'bin'
    directory.mkdir(parents=True, exist_ok=True)
    for name in TOOLS:
        link(directory / name, find_tool(name))
    return directory


def build_basetools(tools):
    subprocess.run(['make', '-C', str(tools / 'Source/C'), f'PYTHON_COMMAND={sys.executable}'], check=True)


def prepare():
    platform = DEVICE / 'firmware'
    tools = WORKSPACE / 'tools/marble-build'
    tree = ROOT / 'firmware/tree'
    copy_sources(platform / 'source', tree)
    link_tools(tools)
    build_basetools(tree / 'Mu_Basecore/BaseTools')
    for name in ('bin', 'venv'):
        link(platform / name, tools / name)
    link(platform / 'Mu-Silicium', tree)
    for name in ('marble_live.dtb', 'marble_live.dts'):
        link(platform / name, platform / 'inputs' / name)
    return platform


if __name__ == '__main__':
    print(prepare())
