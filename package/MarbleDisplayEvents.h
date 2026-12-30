// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once

#define kMarbleSideButtonServiceName "MarbleSideButtonInput"
#define kMarbleDisplayWakeMessage 0xe0014d42u
#define kMarbleDisplayLockMessage 0xe0014d43u

#if defined(__OBJC__) && !defined(KERNEL)
__attribute__((visibility("hidden"))) BOOL marbleWakeLockScreen(void);
#endif
