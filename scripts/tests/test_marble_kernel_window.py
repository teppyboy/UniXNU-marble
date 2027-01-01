#!/usr/bin/env python3
"""Compile the firmware's real kernel-window selector against the board's UEFI memory maps."""
import ctypes
import struct
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / 'package/MarblePkg'
MIB, GIB = 1 << 20, 1 << 30
RESERVED, LOADER_CODE, LOADER_DATA, BS_CODE, BS_DATA, RT_CODE, RT_DATA, FREE = range(8)
STRIDE = 48
SLACK = 2 * MIB
MARGIN = 2 * MIB
MIN_WINDOW = 256 * MIB
MAX_WINDOW = 8 * GIB
ALIGN = 32 * MIB
STEP = 2 * MIB
SUCCESS = 0
OUT_OF_RESOURCES = -0x7ffffffffffffff7  # EFI_OUT_OF_RESOURCES as signed 64-bit


def pack(descriptors):
    return b''.join(struct.pack('<I4xQQQQ8x', kind, start, 0, size >> 12, 0) for kind, start, size in descriptors)


def merge(runs):
    out = []
    for start, end in sorted(runs):
        if out and start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return out


def reference(descriptors):
    """(base, bytes, largest base, largest bytes) for the shared selector."""
    runs = merge([(start, start + size) for kind, start, size in descriptors if kind == FREE and size])
    best, largest = (0, 0), (0, 0)
    for start, end in runs:
        if end - start > largest[1]:
            largest = (start, end - start)
        aligned = (start + ALIGN - 1) & ~(ALIGN - 1)
        if aligned >= end or end - aligned <= SLACK + MARGIN:
            continue
        window = min(end - aligned - SLACK - MARGIN, MAX_WINDOW) & ~(STEP - 1)
        if window < MIN_WINDOW:
            continue
        if window > best[1] or (window == best[1] and aligned > best[0]):
            best = (aligned, window)
    return best, largest


STUB_UEFI = r'''
#ifndef UEFI_H_STUB
#define UEFI_H_STUB
#include <stdint.h>
#include <stddef.h>
typedef uint8_t UINT8; typedef uint16_t UINT16; typedef uint32_t UINT32; typedef uint64_t UINT64;
typedef int64_t INTN; typedef uint64_t UINTN; typedef uint64_t EFI_STATUS; typedef uint64_t EFI_PHYSICAL_ADDRESS;
typedef void VOID; typedef int BOOLEAN; typedef wchar_t CHAR16;
#define TRUE 1
#define FALSE 0
#define IN
#define OUT
#define CONST const
#define MAX_UINT64 ((UINT64)~0ULL)
#define MAX(a,b) ((a)>(b)?(a):(b))
#define MIN(a,b) ((a)<(b)?(a):(b))
#define EFI_SUCCESS ((EFI_STATUS)0)
#define EFI_ERROR(s) ((INTN)(s) < 0)
#define EFI_INVALID_PARAMETER ((EFI_STATUS)0x8000000000000002ULL)
#define EFI_BUFFER_TOO_SMALL ((EFI_STATUS)0x8000000000000005ULL)
#define EFI_OUT_OF_RESOURCES ((EFI_STATUS)0x8000000000000009ULL)
#define EFI_PAGE_SHIFT 12
#define EFI_PAGE_SIZE (1ULL << EFI_PAGE_SHIFT)
#define EFI_SIZE_TO_PAGES(x) (((x) + EFI_PAGE_SIZE - 1) >> EFI_PAGE_SHIFT)
typedef enum { EfiReservedMemoryType, EfiLoaderCode, EfiLoaderData, EfiBootServicesCode, EfiBootServicesData,
  EfiRuntimeServicesCode, EfiRuntimeServicesData, EfiConventionalMemory } EFI_MEMORY_TYPE;
typedef enum { AllocateAnyPages, AllocateMaxAddress, AllocateAddress } EFI_ALLOCATE_TYPE;
typedef struct { UINT32 Type; UINT64 PhysicalStart; UINT64 VirtualStart; UINT64 NumberOfPages; UINT64 Attribute; } EFI_MEMORY_DESCRIPTOR;
typedef struct {
  EFI_STATUS (*GetMemoryMap)(UINTN *, EFI_MEMORY_DESCRIPTOR *, UINTN *, UINTN *, UINT32 *);
  EFI_STATUS (*AllocatePages)(EFI_ALLOCATE_TYPE, EFI_MEMORY_TYPE, UINTN, EFI_PHYSICAL_ADDRESS *);
} EFI_BOOT_SERVICES;
extern EFI_BOOT_SERVICES *gBS;
#endif
'''
STUB_LIB = r'''
#include <Uefi.h>
VOID *AllocatePool(UINTN);
VOID FreePool(VOID *);
'''
STUB_UEFILIB = r'''
#include <Uefi.h>
int TestPrint(const CHAR16 *fmt, ...);
#define Print TestPrint
'''

HARNESS = r'''
#include <Uefi.h>
#include <Library/MemoryAllocationLib.h>
#include <Library/UefiBootServicesTableLib.h>
#include <Library/UefiLib.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>
#include "MarbleKernelWindow.h"

static unsigned char gMap[1 << 16];
static size_t gMapSize, gStride = 48;
static int gFailAlloc, gAllocCalls;
static UINT64 gAllocBase, gAllocPages;
static wchar_t gPrint[4096];

VOID *AllocatePool(UINTN n) { return malloc(n ? (size_t)n : 1); }
VOID FreePool(VOID *p) { free(p); }

int TestPrint(const CHAR16 *fmt, ...) {
  va_list ap; va_start(ap, fmt);
  size_t n = 0;
  for (const CHAR16 *p = fmt; *p && n < 4000; p++) {
    if (*p != L'%') { gPrint[n++] = *p; continue; }
    p++;
    if (*p == L'l' && p[1] == L'x') { n += (size_t)swprintf(gPrint + n, 4000 - n, L"%llx", va_arg(ap, unsigned long long)); p++; }
    else if (*p == L'x') { n += (size_t)swprintf(gPrint + n, 4000 - n, L"%x", va_arg(ap, unsigned)); }
    else if (*p == L'u') { n += (size_t)swprintf(gPrint + n, 4000 - n, L"%u", va_arg(ap, unsigned)); }
    else if (*p == L'r') { n += (size_t)swprintf(gPrint + n, 4000 - n, L"%llx", va_arg(ap, unsigned long long)); }
    else if (*p == L'p') { n += (size_t)swprintf(gPrint + n, 4000 - n, L"%p", va_arg(ap, void *)); }
    else if (*p == L's') { n += (size_t)swprintf(gPrint + n, 4000 - n, L"%s", va_arg(ap, const CHAR16 *)); }
    else if (*p == L'%') { gPrint[n++] = L'%'; }
    else { gPrint[n++] = L'%'; gPrint[n++] = *p; }
  }
  gPrint[n] = 0; va_end(ap);
  return (int)n;
}

static void ReadDesc(size_t offset, UINT32 *type, UINT64 *start, UINT64 *pages) {
  memcpy(type, gMap + offset, 4);
  memcpy(start, gMap + offset + 8, 8);
  memcpy(pages, gMap + offset + 24, 8);
}

static int RangeFree(UINT64 base, UINT64 bytes) {
  UINT64 cursor = base, end = base + bytes;
  while (cursor < end) {
    int advanced = 0;
    for (size_t offset = 0; offset + gStride <= gMapSize; offset += gStride) {
      UINT32 type; UINT64 start, pages;
      ReadDesc(offset, &type, &start, &pages);
      UINT64 stop = start + pages * EFI_PAGE_SIZE;
      if (type != EfiConventionalMemory || !pages || cursor < start || cursor >= stop) continue;
      cursor = stop < end ? stop : end;
      advanced = 1;
      break;
    }
    if (!advanced) return 0;
  }
  return 1;
}

static EFI_STATUS FakeGetMemoryMap(UINTN *MapSize, EFI_MEMORY_DESCRIPTOR *Map, UINTN *MapKey, UINTN *DescriptorSize, UINT32 *DescriptorVersion) {
  *MapKey = 1; *DescriptorSize = gStride; *DescriptorVersion = 2;
  if (*MapSize < gMapSize) { *MapSize = gMapSize; return EFI_BUFFER_TOO_SMALL; }
  memcpy(Map, gMap, gMapSize);
  *MapSize = gMapSize;
  return EFI_SUCCESS;
}

static EFI_STATUS FakeAllocatePages(EFI_ALLOCATE_TYPE Type, EFI_MEMORY_TYPE MemoryType, UINTN Pages, EFI_PHYSICAL_ADDRESS *Memory) {
  gAllocCalls++;
  if (Type != AllocateAddress || MemoryType != EfiBootServicesData) return EFI_INVALID_PARAMETER;
  UINT64 base = *Memory, bytes = (UINT64)Pages << EFI_PAGE_SHIFT;
  if (!base || (base & (MARBLE_KERNEL_WINDOW_STEP - 1)) || !RangeFree(base, bytes)) return EFI_OUT_OF_RESOURCES;
  if (gFailAlloc) return EFI_OUT_OF_RESOURCES;
  gAllocBase = base; gAllocPages = Pages;
  return EFI_SUCCESS;
}

static EFI_BOOT_SERVICES gServices = { FakeGetMemoryMap, FakeAllocatePages };
EFI_BOOT_SERVICES *gBS = &gServices;

void test_reset(const unsigned char *map, size_t size, size_t stride, int fail) {
  gMapSize = size; gStride = stride; gFailAlloc = fail; gAllocCalls = 0; gAllocBase = 0; gAllocPages = 0;
  gPrint[0] = 0;
  memcpy(gMap, map, size);
}

long long test_run(unsigned long long slack, unsigned long long *base, unsigned long long *bytes) {
  UINT64 b = 0, n = 0;
  EFI_STATUS status = MarbleKernelWindowAllocate(slack, &b, &n);
  *base = b; *bytes = n;
  return (long long)status;
}

unsigned long long test_alloc_base(void) { return gAllocBase; }
unsigned long long test_alloc_pages(void) { return gAllocPages; }
int test_alloc_calls(void) { return gAllocCalls; }
const wchar_t *test_print(void) { return gPrint; }
'''


class KernelWindow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='marble-window-')
        work = Path(cls.temp.name)
        for name, text in (('Uefi.h', STUB_UEFI),
                           ('Library/BaseLib.h', '#include <Uefi.h>\n'),
                           ('Library/MemoryAllocationLib.h', STUB_LIB),
                           ('Library/UefiBootServicesTableLib.h', '#include <Uefi.h>\n'),
                           ('Library/UefiLib.h', STUB_UEFILIB)):
            path = work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        (work / 'harness.c').write_text(HARNESS)
        library = work / 'window.dylib'
        subprocess.run(['clang', '-Wall', '-Wextra', '-Werror', '-fsanitize=undefined', '-fno-sanitize-recover=all',
                        '-shared', '-fPIC', '-I', str(work), '-I', str(PACKAGE),
                        str(work / 'harness.c'), str(PACKAGE / 'MarbleKernelWindow.c'), '-o', str(library)], check=True)
        cls.lib = ctypes.CDLL(str(library))
        cls.lib.test_reset.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_int]
        cls.lib.test_run.restype = ctypes.c_longlong
        cls.lib.test_run.argtypes = [ctypes.c_ulonglong, ctypes.POINTER(ctypes.c_ulonglong),
                                     ctypes.POINTER(ctypes.c_ulonglong)]
        cls.lib.test_alloc_base.restype = ctypes.c_ulonglong
        cls.lib.test_alloc_pages.restype = ctypes.c_ulonglong
        cls.lib.test_alloc_calls.restype = ctypes.c_int
        cls.lib.test_print.restype = ctypes.c_wchar_p

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def select(self, descriptors, fail=False, stride=STRIDE):
        blob = pack(descriptors)
        self.lib.test_reset(blob, len(blob), stride, int(fail))
        base, size = ctypes.c_ulonglong(), ctypes.c_ulonglong()
        status = self.lib.test_run(SLACK, ctypes.byref(base), ctypes.byref(size))
        return status, base.value, size.value

    def check_map(self, descriptors):
        (base, size), (largest_base, largest_size) = reference(descriptors)
        status, got_base, got_size = self.select(descriptors)
        if not size:
            self.assertNotEqual(status, SUCCESS)
            self.assertEqual(self.lib.test_alloc_calls(), 0)
            message = self.lib.test_print()
            self.assertIn('no kernel window', message)
            self.assertIn(f'{largest_size:x}', message)
            self.assertIn(f'{largest_base:x}', message)
            return
        self.assertEqual(status, SUCCESS)
        self.assertEqual((got_base, got_size), (base, size))
        self.assertEqual(got_base % ALIGN, 0)
        self.assertEqual(got_size % STEP, 0)
        self.assertGreaterEqual(got_size, MIN_WINDOW)
        self.assertLessEqual(got_size, MAX_WINDOW)
        self.assertEqual(self.lib.test_alloc_calls(), 1)
        self.assertEqual(self.lib.test_alloc_base(), got_base)
        self.assertEqual(self.lib.test_alloc_pages(), (got_size + SLACK) // 4096)
        self.assertIn('kernel window', self.lib.test_print())

    def test_measured_8gb(self):
        descriptors = [
            (FREE, 0x800000000, 0x30000000),          # 768 MiB second run
            (RESERVED, 0x830000000, 0x009d00000),
            (FREE, 0x839d00000, 0x01e00000),
            (FREE, 0x840000000, 0x140000000),         # 5 GiB largest run
            (FREE, 0x80000000, 0x10000000),           # low bank piece
            (BS_DATA, 0x90000000, 0x01000000),
        ]
        self.check_map(descriptors)
        status, base, size = self.select(descriptors)
        self.assertEqual((status, base, size), (SUCCESS, 0x840000000, 5 * GIB - SLACK - MARGIN))

    def test_12gb(self):
        descriptors = [
            (FREE, 0x840000000, 0x240000000),         # 9 GiB run, capped at 8 GiB
            (FREE, 0x800000000, 0x30000000),
            (RESERVED, 0x830000000, 0x009d00000),
            (FREE, 0x80000000, 0x10000000),
        ]
        self.check_map(descriptors)
        status, base, size = self.select(descriptors)
        self.assertEqual((status, base, size), (SUCCESS, 0x840000000, MAX_WINDOW))

    def test_16gb_adjacent_banks_merge(self):
        descriptors = [
            (FREE, 0x980000000, 0x200000000),         # 8 GiB bank, out of address order
            (FREE, 0x840000000, 0x140000000),         # 5 GiB bank adjacent to it
            (FREE, 0x800000000, 0x35300000),
            (FREE, 0x80000000, 0x6a000000),
            (FREE, 0xf4600000, 0x0ba00000),
        ]
        self.check_map(descriptors)
        status, base, size = self.select(descriptors)
        self.assertEqual((status, base, size), (SUCCESS, 0x840000000, MAX_WINDOW))

    def test_fragmented(self):
        descriptors = [
            (FREE, 0x800400000, 0x140400000),         # unaligned start, 5 GiB + 4 MiB
            (FREE, 0x840000000, 0x100000000),         # 4 GiB
            (FREE, 0x980000000, 0x40000000),          # 1 GiB
            (FREE, 0x80000000, 0x08000000),
            (RT_DATA, 0x900000000, 0x02000000),
        ]
        self.check_map(descriptors)
        status, base, size = self.select(descriptors)
        self.assertEqual((status, base, size), (SUCCESS, 0x802000000, 0x13e400000))

    def test_too_small(self):
        for descriptors in (
            [(FREE, 0x840000000, 0x08000000), (FREE, 0x80000000, 0x04000000)],
            [(FREE, 0x840000000, 0x10000000)],        # exactly 256 MiB leaves no slack
            [(RESERVED, 0x840000000, 0x40000000)],
            [],
        ):
            self.check_map(descriptors)

    def test_allocation_refused_prints_reason(self):
        descriptors = [(FREE, 0x840000000, 0x140000000)]
        status, base, size = self.select(descriptors, fail=True)
        self.assertEqual(status, OUT_OF_RESOURCES)
        self.assertEqual((base, size), (0, 0))
        message = self.lib.test_print()
        self.assertIn('refused', message)
        self.assertIn('840000000', message)
        self.assertIn('13fc00000', message)

    def test_large_map_retry(self):
        descriptors = [(FREE, 0x840000000 + index * 0x2000000, 0x2000000) for index in range(400)]
        self.check_map(descriptors)

    def test_firmware_paths_use_shared_selector(self):
        root_storage = (PACKAGE / 'RootStorage.c').read_text()
        root_usb = (PACKAGE / 'RootUsb.c').read_text()
        bootstrap = (PACKAGE / 'Bootstrap.c').read_text()
        self.assertIn('MarbleKernelWindowAllocate', root_storage)
        self.assertIn('MarbleKernelWindowAllocate', root_usb)
        self.assertNotIn('0x200000000ULL', root_storage)
        self.assertNotIn('0x200000000ULL', root_usb)
        for name in ('Bootstrap.inf', 'KernelProbe.inf', 'PanicReader.inf', 'ResidentSelftest.inf'):
            self.assertIn('MarbleKernelWindow.c', (PACKAGE / name).read_text())
        # Both resident USB (root.usb) and native kernel USB (root.nativeusb) enter
        # the same InitializeUsb allocation through MarbleRootUsbPrepare/EnableNative.
        self.assertIn('MarbleRootUsbPrepare(NULL,mRootStage)', bootstrap)
        self.assertIn('MarbleRootUsbEnableNative', bootstrap)

    def test_loader_guard_and_device_tree(self):
        driver = (ROOT / 'shared/sources/DarwinBoot/DarwinBootPkg/Driver/DarwinBoot.c').read_text()
        self.assertIn('(RootStage != NULL) && (RootOffset != MAX_UINTN)', driver)
        self.assertIn('WindowSize = RootStage->KernelBytes', driver)
        patch = (ROOT / 'patches/DarwinBoot/board.patch').read_text()
        self.assertNotIn('-  if (RootStage != NULL) {', patch)
        self.assertIn('WindowSize = RootStage->KernelBytes', driver)
        script = ("import sys\n"
                  "sys.path.insert(0, 'shared/source/scripts')\n"
                  "from unixnu.devicetree import dram_extent, Error\n"
                  "try:\n"
                  "    dram_extent([])\n"
                  "    raise SystemExit('accepted empty memory')\n"
                  "except Error:\n"
                  "    pass\n")
        subprocess.run([sys.executable, '-B', '-c', script], cwd=ROOT, check=True)


class DramExtent(unittest.TestCase):
    def test_board_extent_covers_every_bank(self):
        sys.path.insert(0, str(ROOT / 'shared/source/scripts'))
        from unittest.mock import patch

        from unixnu import devicetree
        banks = [(0x80000000, 0x6a000000), (0xf4600000, 0x0ba00000), (0x800000000, 0x39700000),
                 (0x839d00000, 0x01e00000), (0x840000000, 0x140000000), (0x980000000, 0x200000000)]
        with patch.object(devicetree, 'registers', lambda entry: entry):
            base, size = devicetree.dram_extent([banks])
            with self.assertRaises(devicetree.Error):
                devicetree.dram_extent([])
        # The same test XNU's is_dram_addr() applies.
        for start, length in banks:
            self.assertLess(start + length - 1 - base, size)
        board = tomllib.loads((ROOT / 'board.toml').read_text())
        self.assertEqual(int(board['payload']['dram_size'], 0), size)


if __name__ == '__main__':
    unittest.main()
