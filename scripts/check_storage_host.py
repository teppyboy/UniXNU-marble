#!/usr/bin/env python3
"""Exercise UFS commands, partition selection and durable Data overlays."""
import subprocess
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
STACK=ROOT/'shared/sources'
OUT=ROOT/'build/storage_host'
OUT.mkdir(parents=True,exist_ok=True)

cases=[
    ('RootLayout',STACK/'ShengUfs/tests/RootLayout.cpp',[]),
    ('MarbleLayout',STACK/'ShengUfs/tests/RootLayout.cpp',['-DNATIVE_UFS_ROOT_PARTITION="unixnu"']),
    ('RootCommands',STACK/'ShengUfs/tests/RootCommands.cpp',[]),
    ('SmmuTakeover',STACK/'ShengUfs/tests/SmmuTakeover.cpp',[]),
    ('DataPersistence',STACK/'RamBlock/Test/persist.cpp',[]),
]
for name,source,flags in cases:
    binary=OUT/name
    command=['clang++','-std=c++17','-fsanitize=address,undefined','-g',str(source),'-o',str(binary),*flags]
    if name.endswith('Layout'):
        if sys.platform == 'darwin':
            command+=['-I/opt/homebrew/include','-L/opt/homebrew/lib']
        command+=['-lcrypto']
    subprocess.run(command,check=True,timeout=60)
    with (OUT/(name+'.log')).open('w') as log:
        subprocess.run([str(binary)],check=True,timeout=30,stdout=log,stderr=subprocess.STDOUT)
    print(name,'passed',flush=True)
