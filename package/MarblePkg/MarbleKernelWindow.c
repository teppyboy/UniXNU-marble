// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <Uefi.h>
#include <Library/BaseLib.h>
#include <Library/MemoryAllocationLib.h>
#include <Library/UefiBootServicesTableLib.h>
#include <Library/UefiLib.h>
#include "MarbleKernelWindow.h"

typedef struct {
  UINT64  Base;
  UINT64  End;
} MARBLE_FREE_RUN;

EFI_STATUS
MarbleKernelWindowAllocate (
  IN  UINT64  Slack,
  OUT UINT64  *Base,
  OUT UINT64  *Bytes
  )
{
  EFI_STATUS             Status;
  EFI_MEMORY_DESCRIPTOR  *Map;
  MARBLE_FREE_RUN        *Runs;
  UINTN                  Capacity;
  UINTN                  Size;
  UINTN                  Key;
  UINTN                  DescriptorSize;
  UINT32                 DescriptorVersion;
  UINTN                  Attempt;
  UINTN                  Offset;
  UINTN                  Count;
  UINTN                  RunCount;
  UINTN                  Index;
  UINT64                 BestBase;
  UINT64                 BestBytes;
  UINT64                 LargestBase;
  UINT64                 LargestBytes;

  if ((Base == NULL) || (Bytes == NULL)) {
    return EFI_INVALID_PARAMETER;
  }
  *Base = 0;
  *Bytes = 0;
  Map = NULL;
  Capacity = 0x4000;
  DescriptorSize = 0;
  Status = EFI_BUFFER_TOO_SMALL;
  for (Attempt = 0; Attempt < 6; Attempt++) {
    if (Map == NULL) {
      Map = AllocatePool (Capacity);
      if (Map == NULL) {
        return EFI_OUT_OF_RESOURCES;
      }
    }
    Size = Capacity;
    Status = gBS->GetMemoryMap (&Size, Map, &Key, &DescriptorSize, &DescriptorVersion);
    if (!EFI_ERROR (Status)) {
      Capacity = Size;
      break;
    }
    if (Status != EFI_BUFFER_TOO_SMALL) {
      FreePool (Map);
      return Status;
    }
    FreePool (Map);
    Map = NULL;
    Capacity = Size + 2 * (DescriptorSize ? DescriptorSize : 48);
  }
  if (EFI_ERROR (Status)) {
    if (Map != NULL) {
      FreePool (Map);
    }
    return Status;
  }

  Count = 0;
  for (Offset = 0; Offset + DescriptorSize <= Capacity; Offset += DescriptorSize) {
    EFI_MEMORY_DESCRIPTOR *Descriptor = (EFI_MEMORY_DESCRIPTOR *)((UINT8 *)Map + Offset);
    if ((Descriptor->Type == EfiConventionalMemory) && (Descriptor->NumberOfPages != 0)) {
      Count++;
    }
  }
  Runs = AllocatePool (MAX (Count, 1) * sizeof (*Runs));
  if (Runs == NULL) {
    FreePool (Map);
    Print (L"Marble: no kernel window: memory map of %lu descriptors too large\r\n", (UINT64)Count);
    return EFI_OUT_OF_RESOURCES;
  }
  RunCount = 0;
  for (Offset = 0; Offset + DescriptorSize <= Capacity; Offset += DescriptorSize) {
    EFI_MEMORY_DESCRIPTOR *Descriptor = (EFI_MEMORY_DESCRIPTOR *)((UINT8 *)Map + Offset);
    UINT64 Start;
    UINT64 End;
    if ((Descriptor->Type != EfiConventionalMemory) || (Descriptor->NumberOfPages == 0) ||
        (Descriptor->NumberOfPages > (MAX_UINT64 >> EFI_PAGE_SHIFT))) {
      continue;
    }
    Start = Descriptor->PhysicalStart;
    End = Start + (Descriptor->NumberOfPages << EFI_PAGE_SHIFT);
    if (End <= Start) {
      continue;
    }
    Index = RunCount++;
    while ((Index > 0) && (Runs[Index - 1].Base > Start)) {
      Runs[Index] = Runs[Index - 1];
      Index--;
    }
    Runs[Index].Base = Start;
    Runs[Index].End = End;
  }
  FreePool (Map);

  // Adjacent conventional descriptors form one run; firmware may not merge them.
  Index = 0;
  for (Offset = 1; Offset < RunCount; Offset++) {
    if (Runs[Offset].Base <= Runs[Index].End) {
      Runs[Index].End = MAX (Runs[Index].End, Runs[Offset].End);
    } else {
      Runs[++Index] = Runs[Offset];
    }
  }
  RunCount = (RunCount == 0) ? 0 : Index + 1;

  BestBase = 0;
  BestBytes = 0;
  LargestBase = 0;
  LargestBytes = 0;
  for (Offset = 0; Offset < RunCount; Offset++) {
    UINT64 Start = Runs[Offset].Base;
    UINT64 End = Runs[Offset].End;
    UINT64 Aligned;
    UINT64 Available;
    UINT64 Window;
    if ((End - Start) > LargestBytes) {
      LargestBytes = End - Start;
      LargestBase = Start;
    }
    if (Start > MAX_UINT64 - (MARBLE_KERNEL_WINDOW_ALIGN - 1)) {
      continue;
    }
    Aligned = (Start + (MARBLE_KERNEL_WINDOW_ALIGN - 1)) & ~(MARBLE_KERNEL_WINDOW_ALIGN - 1);
    if (Aligned >= End) {
      continue;
    }
    Available = End - Aligned;
    if (Available <= Slack + MARBLE_KERNEL_WINDOW_MARGIN) {
      continue;
    }
    Window = Available - Slack - MARBLE_KERNEL_WINDOW_MARGIN;
    if (Window > MARBLE_KERNEL_WINDOW_MAX) {
      Window = MARBLE_KERNEL_WINDOW_MAX;
    }
    Window &= ~(MARBLE_KERNEL_WINDOW_STEP - 1);
    if (Window < MARBLE_KERNEL_WINDOW_MIN) {
      continue;
    }
    if ((Window > BestBytes) || ((Window == BestBytes) && (Aligned > BestBase))) {
      BestBase = Aligned;
      BestBytes = Window;
    }
  }
  FreePool (Runs);

  if (BestBytes == 0) {
    Print (L"Marble: no kernel window: need at least 0x%lx bytes plus 0x%lx slack at 0x%lx alignment; largest free run 0x%lx at 0x%lx\r\n",
           (UINT64)MARBLE_KERNEL_WINDOW_MIN, Slack, (UINT64)MARBLE_KERNEL_WINDOW_ALIGN, LargestBytes, LargestBase);
    return EFI_OUT_OF_RESOURCES;
  }
  {
    EFI_PHYSICAL_ADDRESS Address = BestBase;
    Status = gBS->AllocatePages (AllocateAddress, EfiBootServicesData, EFI_SIZE_TO_PAGES (BestBytes + Slack), &Address);
    if (EFI_ERROR (Status)) {
      Print (L"Marble: kernel window 0x%lx bytes plus 0x%lx slack at 0x%lx refused: %r\r\n",
             BestBytes, Slack, BestBase, Status);
      return Status;
    }
  }
  Print (L"Marble: kernel window 0x%lx bytes at 0x%lx plus 0x%lx slack\r\n", BestBytes, BestBase, Slack);
  *Base = BestBase;
  *Bytes = BestBytes;
  return EFI_SUCCESS;
}
