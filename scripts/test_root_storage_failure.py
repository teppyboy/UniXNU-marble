#!/usr/bin/env python3
"""A failed UFS boot must reach BootReturn, which serves the firmware log over USB."""
import subprocess
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / 'package/MarblePkg/Bootstrap.c'

HARNESS = r'''
#include <assert.h>
#include <stddef.h>
#define EFI_ERROR(s) ((s) != 0)
#define Print(...) ((void)0)
typedef unsigned long EFI_STATUS;
static int mRootStage, mTemporaryKernelBytes, served;
static void *mTemporaryKernel;
static EFI_STATUS storage;
static EFI_STATUS MarbleRootUsbPrepare(void *stage, int wait) { (void)stage; (void)wait; return 0; }
static EFI_STATUS MarbleRootStorage(void *kernel, int bytes) { (void)kernel; (void)bytes; return storage; }
static EFI_STATUS BootReturn(EFI_STATUS status, int checkpoint) { served = checkpoint; return status; }
static EFI_STATUS boot(void) {
  EFI_STATUS Status;
%s
  return 0;
}
int main(void) {
  assert(boot() == 0 && served == 0);
  storage = 14; /* EFI_NOT_FOUND: no unixnu partition */
  assert(boot() == 14);
  assert(served == 11);
  return 0;
}
'''


class StorageFailure(unittest.TestCase):
    def test_a_failed_ufs_boot_serves_the_firmware_log(self):
        text = SOURCE.read_text()
        start = text.index('    Status=MarbleRootUsbPrepare(NULL,mRootStage);')
        block = text[start:text.index('    if (mBootPanelHz) {', start)]
        with tempfile.TemporaryDirectory() as work:
            source, binary = Path(work) / 'boot.c', Path(work) / 'boot'
            source.write_text(HARNESS.replace('%s', block))
            subprocess.run(['clang', '-Wall', '-Wextra', '-Werror', str(source), '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)


if __name__ == '__main__':
    unittest.main()
