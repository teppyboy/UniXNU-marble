#ifndef MARBLE_TEST_KERN_THREAD_H
#define MARBLE_TEST_KERN_THREAD_H
#include <stdint.h>
#ifdef MARBLE_TEST_KERNEL_THREAD_POINTER
typedef void *thread_t;
typedef int wait_result_t;
typedef int kern_return_t;
typedef void *event_t;
#else
#include <mach/mach_types.h>
typedef int wait_result_t;
typedef int kern_return_t;
typedef void *event_t;
#endif
#ifdef __cplusplus
extern "C" {
#endif
void thread_set_thread_name(thread_t thread, const char *name);
thread_t current_thread(void);
kern_return_t kernel_thread_start(void (*start)(void *, wait_result_t), void *arg, thread_t *thread);
void thread_deallocate(thread_t thread);
void thread_wakeup(event_t event);
void IOSleep(unsigned milliseconds);
#ifdef __cplusplus
}
#endif
#endif
