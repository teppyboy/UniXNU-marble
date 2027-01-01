#!/usr/bin/env python3
"""The log buffer served over USB after a failed boot must also carry the screen."""
import subprocess
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / 'package/MarblePkg/Bootstrap.c'

HARNESS = r'''
#include <assert.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#define STATIC static
#define VOID void
#define L(x) x
#define EFI_NOT_READY 6
#define ROOT_STAGE_GUID {0}
#define ROOT_STAGE_MAGIC 1
#define ROOT_STAGE_VERSION 1
#define EFI_SIZE_TO_PAGES(n) (n)
#define ZeroMem(p,n) memset((p),0,(n))
#define CopyMem memcpy
#define CompareGuid(a,b) (memcmp((a),(b),sizeof(EFI_GUID))==0)
#define Print(...) ((void)0)
typedef uint8_t UINT8; typedef uint16_t CHAR16; typedef uintptr_t UINTN; typedef UINTN EFI_STATUS;
typedef struct { int x; } EFI_GUID;
typedef struct { UINTN Address, Bytes; } ROOT_STAGE_EXTENT;
typedef struct { UINTN Bytes, Count; ROOT_STAGE_EXTENT Extents[1]; } DISK;
typedef struct { UINTN Magic, Version, KernelBase, ReturnCount; DISK Disks[3]; } ROOT_STAGE_TABLE;
typedef struct { EFI_GUID VendorGuid; void *VendorTable; } TABLE;
static void FreePagesStub(UINTN a, UINTN n) { (void)a; (void)n; }
static void TimerStub(int a, int b, int c, void *d) { (void)a; (void)b; (void)c; (void)d; }
static struct { void (*FreePages)(UINTN, UINTN); void (*SetWatchdogTimer)(int, int, int, void *); }
  services={FreePagesStub,TimerStub}, *gBS=&services;
static struct { void *OutputString; } console;
static struct { UINTN NumberOfTableEntries; TABLE *ConfigurationTable; void *unused; typeof(console) *ConOut; }
  table={0,NULL,NULL,&console}, *gST=&table;
static void *mOutputString;
static CHAR16 mBootText[32768]; static UINTN mBootTextUsed;
static UINT8 mFirmwareLog[0x100000];
static int served;
static void MarbleWatchdogCall(unsigned a, int b, int c, void *d) { (void)a; (void)b; (void)c; (void)d; }
static void *AllocatePages(UINTN n) { return malloc(n); }
static void CaptureBootScreen(UINT8 *buffer, UINTN capacity) {
  assert(capacity == 0x100000 - 65536);
  memcpy(buffer, "ROOTRGB1", 8);
}
static EFI_STATUS MarbleRootUsbResume(ROOT_STAGE_TABLE *stage) {
  (void)stage;
  served = !memcmp(mFirmwareLog + 65536, "ROOTRGB1", 8) && mFirmwareLog[0] == 'U';
  return 0;
}
%s
int main(void) {
  mFirmwareLog[0] = 'U';
  assert(BootReturn(14, 11) == 14);
  assert(served);
  return 0;
}
'''


class BootReturnScreen(unittest.TestCase):
    def test_the_served_log_carries_the_screen(self):
        text = SOURCE.read_text()
        start = text.index('STATIC EFI_STATUS\nBootReturn(')
        block = text[start:text.index('EFI_STATUS\nMarbleRootStorageReturn(', start)]
        with tempfile.TemporaryDirectory() as work:
            source, binary = Path(work) / 'boot.c', Path(work) / 'boot'
            source.write_text(HARNESS.replace('%s', block))
            subprocess.run(['clang', '-w', '-fshort-wchar', str(source), '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)


if __name__ == '__main__':
    unittest.main()
