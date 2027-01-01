// SPDX-License-Identifier: BSD-2-Clause-Patent
#ifndef MARBLE_KERNEL_WINDOW_H
#define MARBLE_KERNEL_WINDOW_H

#include <Uefi.h>

// XNU's 16 KiB page tables map the kernel with 32 MiB L2 blocks, so the window
// base keeps the kernel's 32 MiB congruence and is 2 MiB aligned.
#define MARBLE_KERNEL_WINDOW_ALIGN  0x02000000ULL
#define MARBLE_KERNEL_WINDOW_STEP   0x00200000ULL
#define MARBLE_KERNEL_WINDOW_MIN    0x10000000ULL
#define MARBLE_KERNEL_WINDOW_MAX    0x200000000ULL
// Headroom kept past the window for the loader's 2 MiB block alignment.
#define MARBLE_KERNEL_WINDOW_SLACK  0x00200000ULL
// Headroom left free at the end of the run: firmware pool pages taken between
// the memory-map snapshot and AllocatePages would otherwise consume the window.
#define MARBLE_KERNEL_WINDOW_MARGIN 0x00200000ULL

// Allocate the largest free conventional-memory window from the live UEFI
// memory map. Returns EFI_OUT_OF_RESOURCES with a printed reason when none fits.
EFI_STATUS
MarbleKernelWindowAllocate (
  IN  UINT64  Slack,
  OUT UINT64  *Base,
  OUT UINT64  *Bytes
  );

#endif
