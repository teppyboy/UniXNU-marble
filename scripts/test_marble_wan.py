"""Check the IPA 5.1 admission gate shared by WDS and the modem worker."""
from pathlib import Path
import subprocess
import tempfile
import unittest


class MarbleWan(unittest.TestCase):
    def test_transport_ready(self):
        package = Path(__file__).resolve().parents[1] / 'package'
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'wan'
            subprocess.run(['clang++', '-std=c++17', '-Wall', '-Werror', '-I', package,
                            '-x', 'c++', '-', '-o', exe], check=True, text=True, input=r'''
#include <cassert>
#include "MarbleWanRegisters.h"
int main() {
    uint32_t wan[30] = {1,5,0,18,0,0,0,2,2}, timers[12] = {};
    assert(mwTransportReady(wan, timers));
    timers[0] = 1;
    assert(!mwTransportReady(wan, timers));
    wan[3] = 22;
    assert(!mwTransportReady(wan, timers));
    timers[7] = timers[11] = 1;
    assert(mwTransportReady(wan, timers));
    wan[3] = 23;
    assert(!mwTransportReady(wan, timers));
    wan[3] = 22;
    wan[2] = 1;
    assert(!mwTransportReady(wan, timers));
    wan[2] = 0;
    wan[8] = 0;
    assert(!mwTransportReady(wan, timers));
}
''')
            subprocess.run([exe], check=True)
