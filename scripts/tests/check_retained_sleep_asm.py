"""Check the actual arm64 instructions emitted by the Darwin assembler."""
import re
import subprocess
import sys
import tempfile
from pathlib import Path

source = (Path(__file__).resolve().parents[2]/'package/MarbleCpuSleep.c').read_text()
instructions = re.findall(r'__asm__ volatile\("([^"]+)"', source)
with tempfile.TemporaryDirectory() as tmp:
    obj = Path(tmp)/'sleep.o'
    assembly = '\n'.join(instructions).replace('%0', 'x8').replace('%1', 'x9')
    assembly = assembly.replace(r'\n\t', '\n\t')
    subprocess.run(['clang','-target','arm64-apple-darwin','-x','assembler','-c','-','-o',obj],
                   input=assembly, text=True, check=True)
    disassemble = ['llvm-objdump', '-d'] if sys.platform == 'linux' else ['xcrun', 'otool', '-tv']
    listing = subprocess.check_output([*disassemble, obj], text=True).lower()
    for name in ('cntfrq_el0','cntv_cval_el0','cntv_ctl_el0','wfi','sev','smc'):
        assert name in listing, listing
    # 4 msr cntv_ctl_el0 in the sleep loop plus 1 mrs in the deadline read.
    assert listing.count('cntv_ctl_el0') == 5, listing
    assert listing.count('isb') == 4, listing
print('PASS: physical frequency, virtual timer, PSCI smc, barriers and idle instructions')
