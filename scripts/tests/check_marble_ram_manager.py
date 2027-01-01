#!/usr/bin/env python3
"""Host check of the Qualcomm RamManagerLib: the partition count it returns and its cached table."""
import subprocess
import tempfile
from pathlib import Path

repo = Path(__file__).resolve().parents[2]
source = repo / 'firmware/source/Silicon/Qualcomm/QcomPkg/Library/RamManagerLib/RamManager.c'
header = repo / 'firmware/source/Silicon/Silicium/SiliciumPkg/Include/Library/RamManagerLib.h'

STUBS = {
    'Library/DebugLib.h': '''
#include <stdint.h>
#include <stddef.h>
typedef uint8_t UINT8; typedef uint16_t UINT16; typedef uint32_t UINT32; typedef uint64_t UINT64;
typedef uint64_t UINTN; typedef uint64_t EFI_PHYSICAL_ADDRESS; typedef void VOID; typedef int BOOLEAN;
typedef uint64_t EFI_STATUS;
typedef struct { UINT32 a; UINT16 b; UINT16 c; UINT8 d[8]; } EFI_GUID;
typedef struct { UINT64 x[4]; } EFI_SYSTEM_TABLE;
typedef VOID *EFI_HANDLE;
#define EFI_SUCCESS 0ULL
#define EFI_BUFFER_TOO_SMALL 5ULL
#define EFI_OUT_OF_RESOURCES 9ULL
#define EFI_ERROR(s) ((s) != EFI_SUCCESS)
#define EFI_D_ERROR 0x80000000U
#define DEBUG(...) do { } while (0)
#define EFIAPI
#define STATIC static
#define IN
#define OUT
#define CONST const
#define TRUE 1
#define FALSE 0
''',
    'Library/UefiBootServicesTableLib.h': '''
typedef struct {
  EFI_STATUS (*LocateProtocol) (EFI_GUID *Protocol, VOID *Registration, VOID *Interface);
} EFI_BOOT_SERVICES;
extern EFI_BOOT_SERVICES *gBS;
''',
    'Library/MemoryAllocationLib.h': '''
VOID *AllocateZeroPool (UINTN Size);
VOID FreePool (VOID *Buffer);
''',
    'Library/RamManagerLib.h': f'#include "{header}"\n',
    'Protocol/EFIRamPartition.h': '''
typedef struct _RamPartition { UINT64 Base; UINT64 AvailableLength; } RamPartitionEntry;
typedef struct _EFI_RAMPARTITION_PROTOCOL EFI_RAMPARTITION_PROTOCOL;
typedef EFI_STATUS (EFIAPI *EFI_RAMPARTITION_GETRAMPARTITIONS) (
    EFI_RAMPARTITION_PROTOCOL *This, RamPartitionEntry *RamPartitions, UINT32 *NumPartition);
struct _EFI_RAMPARTITION_PROTOCOL { EFI_RAMPARTITION_GETRAMPARTITIONS GetRamPartitions; };
extern EFI_GUID gEfiRamPartitionProtocolGuid;
''',
}

# More partitions than a UINT8 count holds, so a truncated count shows up.
PARTITIONS = 300

HARNESS = '''
#include <Library/DebugLib.h>
#include <Library/UefiBootServicesTableLib.h>
#include <Library/MemoryAllocationLib.h>
#include <Library/RamManagerLib.h>
#include <Protocol/EFIRamPartition.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define PARTITIONS 0

STATIC RamPartitionEntry Partitions[PARTITIONS];

STATIC EFI_STATUS EFIAPI
FakeGetRamPartitions (EFI_RAMPARTITION_PROTOCOL *This, RamPartitionEntry *Table, UINT32 *NumPartition)
{
  (void)This;
  if ((Table == NULL) || (*NumPartition < PARTITIONS)) {
    *NumPartition = PARTITIONS;
    return EFI_BUFFER_TOO_SMALL;
  }
  memcpy (Table, Partitions, sizeof (Partitions));
  *NumPartition = PARTITIONS;
  return EFI_SUCCESS;
}

STATIC EFI_RAMPARTITION_PROTOCOL mProtocol = { FakeGetRamPartitions };

STATIC EFI_STATUS
FakeLocateProtocol (EFI_GUID *Protocol, VOID *Registration, VOID *Interface)
{
  (void)Protocol; (void)Registration;
  *(EFI_RAMPARTITION_PROTOCOL **)Interface = &mProtocol;
  return EFI_SUCCESS;
}

STATIC EFI_BOOT_SERVICES mBootServices = { FakeLocateProtocol };
EFI_BOOT_SERVICES *gBS = &mBootServices;
EFI_GUID gEfiRamPartitionProtocolGuid;

VOID *AllocateZeroPool (UINTN Size) { return calloc (1, Size ? Size : 1); }
VOID FreePool (VOID *Buffer) { free (Buffer); }

EFI_STATUS GetRamPartitions (EFI_HANDLE ImageHandle, EFI_SYSTEM_TABLE *SystemTable);

int
main (VOID)
{
  EFI_STATUS        Status;
  EFI_MEMORY_RANGE *Range = NULL;
  UINT32            Count;
  UINT32            Pass;
  UINT32            Index;

  for (Index = 0; Index < PARTITIONS; Index++) {
    Partitions[Index].Base            = 0x80000000ULL + ((UINT64)Index << 21);
    Partitions[Index].AvailableLength = 0x100000ULL + Index;
  }

  Status = GetRamPartitions (NULL, NULL);
  if (EFI_ERROR (Status)) {
    printf ("constructor failed: %llu\\n", (unsigned long long)Status);
    return 1;
  }

  // The table the library caches must survive the first call.
  for (Pass = 0; Pass < 2; Pass++) {
    Count  = 0;
    Range  = NULL;
    Status = GetUsableMemoryRanges (&Range, (VOID *)&Count);
    if (EFI_ERROR (Status)) {
      printf ("pass %u: status %llu\\n", Pass, (unsigned long long)Status);
      return 1;
    }
    if (Count != PARTITIONS) {
      printf ("pass %u: count %u, expected %u\\n", Pass, Count, PARTITIONS);
      return 1;
    }
    for (Index = 0; Index < Count; Index++) {
      if ((Range[Index].Address != Partitions[Index].Base) ||
          (Range[Index].Length  != Partitions[Index].AvailableLength)) {
        printf ("pass %u: range %u differs\\n", Pass, Index);
        return 1;
      }
    }
    FreePool (Range);
  }

  printf ("PASS: %u RAM partitions returned on two calls\\n", (unsigned int)PARTITIONS);
  return 0;
}
'''.replace('#define PARTITIONS 0', f'#define PARTITIONS {PARTITIONS}')

with tempfile.TemporaryDirectory(prefix='marble-ram-manager-') as temporary:
    work = Path(temporary)
    for name, text in STUBS.items():
        (work / 'include' / name).parent.mkdir(parents=True, exist_ok=True)
        (work / 'include' / name).write_text(text)
    (work / 'harness.c').write_text(HARNESS)
    exe = work / 'harness'
    subprocess.run(['clang', '-std=c11', '-Wall', '-Wextra', '-Werror', '-fsanitize=address,undefined',
                    '-fno-sanitize-recover=all', '-Wno-unused-parameter', '-g', '-I', str(work / 'include'),
                    str(work / 'harness.c'), str(source), '-o', str(exe)], check=True)
    subprocess.run([str(exe)], check=True)
