"""Compile NativeMetal's clean-room fragment for A725 and confirm cache reuse."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from marble_native_metal import NM_REPO, build_air_precompiler
from target import BUILD, INPUTS

out = BUILD / 'metal-host'
air = NM_REPO / 'cpp/air-to-nir'
if not (INPUTS / 'mesa-host/build.ninja').is_file():
    raise SystemExit('Run scripts/build_marble_mesa.py --host first')
compiler = build_air_precompiler(out)
with tempfile.TemporaryDirectory() as work:
    root = Path(work)
    generator = root / 'fixture'
    subprocess.run(['clang++', '-std=c++20', '-I', air/'tests', '-I', air/'include',
                    '-I', NM_REPO/'schema/include', out/'mtlb_parser.o', '-x', 'c++', '-',
                    '-o', generator], check=True, text=True, input='''
#include "cleanroom_sibling_mtlb_fixture.hpp"
#include <cstdio>
int main() {
    using namespace nm_test_fixture;
    auto m = build_synthetic_mtlb({
        {"fragment_main", 1, kBcCallerVisRef, sizeof(kBcCallerVisRef), true},
        {"ColorConvert_f32", 4, kBcSiblingV1, sizeof(kBcSiblingV1), true},
        {"ScaleAlpha", 4, kBcTransitiveHelper, sizeof(kBcTransitiveHelper), true},
    });
    return fwrite(m.data(), 1, m.size(), stdout) != m.size();
}
''')
    library = root / 'test.metallib'
    library.write_bytes(subprocess.check_output([generator]))
    for key in ('cache_stores', 'cache_hits'):
        report = json.loads(subprocess.check_output(
            [compiler, library, '--chip', 'a725', '--cache-dir', root/'cache']))
        assert report['pass'] == 1 and not report['fail'] and report[key] == 1, report
        print(key, report[key], 'IR3 bytes', report['ir3_bytes'])
