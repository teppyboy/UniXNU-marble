#ifndef MARBLE_TEST_IOLOCKS_H
#define MARBLE_TEST_IOLOCKS_H
#include <stdbool.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
typedef struct IOLock IOLock;
IOLock *IOLockAlloc(void);
void IOLockLock(IOLock *lock);
void IOLockUnlock(IOLock *lock);
void IOLockWakeup(IOLock *lock, void *event, bool wakeAll);
void IOLockSleep(IOLock *lock, void *event, int interruptible);
void IOLockSleepDeadline(IOLock *lock, void *event, uint64_t deadline, int interruptible);
#define THREAD_UNINT 0
#ifdef __cplusplus
}
#endif
#endif
