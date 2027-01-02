// SPDX-License-Identifier: BSD-2-Clause-Patent
// Compiled against the native kernel's private layout, like its IRQ helpers.
#define MACH_KERNEL_PRIVATE 1
#include <kern/processor.h>
#include <kern/thread.h>
#include <arm/cpu_data.h>
#include <arm/cpu_data_internal.h>

/* Native retained suspend. XNU owns the CPU shutdown/resume contexts; this
 * board hook supplies a wakeable WFI/WFE state without an Apple PMGR reset.
 * The ADT omits CPU1 only when the firmware owns USB. */
#include <pexpert/pexpert.h>
#include <arm/machine_routines.h>
#include "MarbleWifi.h"

extern void arm_init_cpu(cpu_data_t *, uint64_t) __attribute__((noreturn));
extern void native_marble_cpu_idle(unsigned, _Bool);
extern void native_marble_cpu_l3_sleep(_Bool);
extern uint32_t native_resident_pending_wake_command(void);
extern _Bool native_resident_usb_needs_poll(void);
// [0..23] original counters; [24] last PSCI suspend state used (0 = WFI),
// [25] park timeouts, [26] kernel-deadline wake exits, [27] last kernel deadline,
// [28] last registered deadline, [29] WFI fallbacks, [30] standby successes,
// [31] last park failure mask (also mirrored in [7] on every entry).
volatile uint64_t marble_system_sleep[32];
volatile uint64_t marble_system_sleep_wait[8];
volatile uint64_t marble_wifi_retained_batch[3]; // deferred, deadline, other wake
// Registered kernel wake deadline in cntvct ticks; 0 = none. XNU's pending
// virtual-timer compare is read at entry and also honored.
volatile uint64_t marble_wake_deadline;
extern _Bool native_marble_touch_wake(uint32_t);
extern void armcpu_clear_virtual_timer_pending(void);
extern int armcpu_spi_mask(uint32_t intid, _Bool masked);
extern void native_marble_battery_mark_wake(void) __attribute__((weak_import));
static uint64_t wifi_hold_until;
static unsigned wifi_batch_enabled;
static unsigned retained_sleep_enabled;
static unsigned retained_user_wake;
static unsigned retained_parked[8], retained_release[8];

/* DTS idle-states (firmware/inputs/marble_live.dts:711-755): SILVER_OFF/GOLD_OFF
 * rail-pc 0x40000004, CLUSTER_PWR_DN l3-off 0x41000044, APSS_OFF llcc-off
 * 0x4100c344. The last parked CPU requests the deepest advertised state. */
#define MARBLE_PSCI_SUSPEND_APSS_OFF 0x4100c344u

void native_marble_sleep_set_wake_deadline(uint64_t absolute_ticks)
{
    __atomic_store_n(&marble_wake_deadline, absolute_ticks, __ATOMIC_RELEASE);
}
uint64_t native_marble_sleep_get_wake_deadline(void)
{
    return __atomic_load_n(&marble_wake_deadline, __ATOMIC_ACQUIRE);
}

static uint64_t retained_counter(void)
{
    uint64_t value;
    __asm__ volatile("mrs %0,cntpct_el0":"=r"(value));
    return value;
}

/* Earliest retained-sleep deadline in virtual-counter ticks; 0 = none.
 * kernel_deadline is XNU's pending virtual-timer compare, so a scheduled wake
 * is honored instead of being overwritten by the batching deadline. */
uint64_t marble_retained_deadline(uint64_t now, uint64_t kernel_deadline,
    int wifi_deferred, uint64_t wifi_deadline, _Bool bounded_recheck,
    uint64_t recheck_deadline, uint64_t registered_deadline)
{
    uint64_t deadline = 0;
    (void)now;
    if (wifi_deferred) deadline = wifi_deadline;
    if (bounded_recheck && recheck_deadline && (!deadline || recheck_deadline < deadline))
        deadline = recheck_deadline;
    if (kernel_deadline && (!deadline || kernel_deadline < deadline))
        deadline = kernel_deadline;
    if (registered_deadline && (!deadline || registered_deadline < deadline))
        deadline = registered_deadline;
    return deadline;
}

/* Bounded park wait. Returns 0 when every CPU in required_mask is parked
 * (self is already parked), -1 on timeout with the observed mask. */
int marble_retained_park_wait(unsigned required_mask, unsigned self,
    volatile unsigned *parked, unsigned *parked_mask_out,
    uint64_t timeout_ticks, uint64_t (*now_fn)(void))
{
    const uint64_t start = now_fn();
    unsigned mask = 0;
    for (unsigned i = 0; i < 8u; ++i) {
        if (!(required_mask & (1u << i))) continue;
        if (i == self) { mask |= 1u << i; continue; }
        for (;;) {
            if (__atomic_load_n(&parked[i], __ATOMIC_ACQUIRE)) { mask |= 1u << i; break; }
            if (now_fn() - start >= timeout_ticks) {
                if (parked_mask_out) *parked_mask_out = mask;
                return -1;
            }
            __asm__ volatile("yield");
        }
    }
    if (parked_mask_out) *parked_mask_out = mask;
    return 0;
}

/* Pending kernel wake deadline from the virtual timer XNU armed before sleep.
 * The compare value is in virtual-counter ticks (same clock as cntvct_el0),
 * and a due compare must be returned even when already <= now: the loop then
 * exits immediately instead of cancelling XNU's timer and sleeping forever. */
static uint64_t retained_kernel_deadline(void)
{
    uint64_t ctl = 0, cval = 0;
    __asm__ volatile("mrs %0,cntv_ctl_el0":"=r"(ctl));
    __asm__ volatile("mrs %0,cntv_cval_el0":"=r"(cval));
    if (ctl & 1ULL) return cval;
    return 0;
}

int marble_psci_cpu_suspend(uint32_t power_state)
{
    register uint64_t x0 __asm__("x0") = 0xc4000001ULL;
    register uint64_t x1 __asm__("x1") = power_state;
    register uint64_t x2 __asm__("x2") = 0;
    register uint64_t x3 __asm__("x3") = 0;
    __asm__ volatile("smc #0" : "+r"(x0), "+r"(x1), "+r"(x2), "+r"(x3)
        :: "x4","x5","x6","x7","x8","x9","x10","x11","x12","x13","x14","x15","x16","x17","memory");
    return (int)(int32_t)x0;
}

void native_marble_system_sleep_configure(void);
int native_marble_cpu_sleep_ready(void);
int native_marble_retained_user_wake(void);
int native_marble_cpu_resume_request(unsigned);
void native_marble_retained_sleep(void *) __attribute__((noreturn));

void native_marble_system_sleep_configure(void)
{
    unsigned enabled=0;
    PE_parse_boot_argn("marble-sleep", &enabled, sizeof(enabled));
    unsigned wifi_batch = 0;
    PE_parse_boot_argn("marble-wlan-batch", &wifi_batch, sizeof(wifi_batch));
    wifi_batch_enabled = wifi_batch == 1;
    __atomic_store_n(&retained_sleep_enabled,enabled==1,__ATOMIC_RELEASE);
    marble_system_sleep[0]=enabled==1;
}
int native_marble_cpu_sleep_ready(void)
{
    return __atomic_load_n(&retained_sleep_enabled,__ATOMIC_ACQUIRE)!=0;
}
int native_marble_retained_user_wake(void)
{
    return __atomic_load_n(&retained_user_wake,__ATOMIC_ACQUIRE)!=0;
}
int native_marble_cpu_resume_request(unsigned cpu)
{
    if(cpu>=8 || !__atomic_load_n(&retained_parked[cpu],__ATOMIC_ACQUIRE))return 0;
    __atomic_store_n(&retained_release[cpu],1,__ATOMIC_RELEASE);
    __asm__ volatile("dsb ishst\n\tsev":::"memory");
    return 1;
}
static void publish_retained_sleep(void)
{
    const uintptr_t first=(uintptr_t)marble_system_sleep & ~(uintptr_t)63;
    const uintptr_t end=(uintptr_t)marble_system_sleep+sizeof(marble_system_sleep);
    for(uintptr_t line=first;line<end;line+=64)__asm__ volatile("dc cvac,%0"::"r"(line):"memory");
    const uintptr_t wait_first=(uintptr_t)marble_system_sleep_wait & ~(uintptr_t)63;
    const uintptr_t wait_end=(uintptr_t)marble_system_sleep_wait+sizeof(marble_system_sleep_wait);
    for(uintptr_t line=wait_first;line<wait_end;line+=64)__asm__ volatile("dc cvac,%0"::"r"(line):"memory");
    __asm__ volatile("dsb sy":::"memory");
}

void native_marble_retained_sleep(void *opaque)
{
    cpu_data_t *cdp=(cpu_data_t *)opaque;
    const unsigned cpu=cdp->cpu_number;
    uint64_t mpidr,start,frequency;
    __asm__ volatile("mrs %0,mpidr_el1":"=r"(mpidr));
    const unsigned physical=(mpidr>>8)&0xff;
    if(cpu>=8)__builtin_trap();
    __atomic_store_n(&retained_release[cpu],0,__ATOMIC_RELAXED);
    if(cdp!=&BootCpuData) {
        // Parked CPUs must stay quiescent during system sleep: mask IRQs before
        // publishing readiness so pending wake interrupts are not consumed on
        // a non-boot CPU while the boot CPU sleeps. Resume is via SEV/release.
        const _Bool interrupts=ml_set_interrupts_enabled(false);
        native_marble_cpu_idle(physical,1);
        ++marble_system_sleep[8+cpu];
        __atomic_store_n(&retained_parked[cpu],1,__ATOMIC_RELEASE);
        while(!__atomic_load_n(&retained_release[cpu],__ATOMIC_ACQUIRE))__asm__ volatile("wfe":::"memory");
        ml_set_interrupts_enabled(interrupts);
        goto resume_cpu;
    }
    native_marble_cpu_idle(physical,1);
    ++marble_system_sleep[8+cpu];
    // Publish readiness after the CPU's final clock vote and entry record.
    __atomic_store_n(&retained_parked[cpu],1,__ATOMIC_RELEASE);
    if(cdp==&BootCpuData) {
        __asm__ volatile("mrs %0,cntfrq_el0":"=r"(frequency));
        unsigned required = 1u << cpu;
        const int maximum=ml_get_max_cpu_number();
        for(int i=0;i<=maximum && i<8;++i) {
            if(i==(int)cpu || !CpuDataEntries[i].cpu_data_vaddr)continue;
            required |= 1u << i;
        }
        unsigned parked_mask = 0;
        if (marble_retained_park_wait(required, cpu, retained_parked, &parked_mask,
                frequency / 10, retained_counter) != 0) {
            // A stuck/offline CPU must not hang system sleep. Record it and
            // release the CPUs that did park.
            marble_system_sleep[7] = parked_mask;
            marble_system_sleep[31] = parked_mask;
            ++marble_system_sleep[25];
            for (unsigned i = 0; i < 8u; ++i)
                if (i != cpu && (parked_mask & (1u << i)))
                    __atomic_store_n(&retained_release[i], 1u, __ATOMIC_RELEASE);
            __asm__ volatile("dsb ishst\n\tsev":::"memory");
            __atomic_store_n(&retained_parked[cpu], 0u, __ATOMIC_RELEASE);
            goto resume_cpu;
        }
        marble_system_sleep[7] = parked_mask;
        // XNU's pending timer compare is the registered kernel wake deadline.
        const uint64_t kernel_deadline = retained_kernel_deadline();
        __asm__ volatile("mrs %0,cntpct_el0":"=r"(start));
        native_marble_cpu_l3_sleep(1);
        // Each retained-sleep interval publishes its own wake source.
        __atomic_store_n(&retained_user_wake,0,__ATOMIC_RELAXED);
        marble_system_sleep[0]=2;++marble_system_sleep[1];marble_system_sleep[4]=start;
        marble_system_sleep[27]=kernel_deadline;
        marble_system_sleep[28]=__atomic_load_n(&marble_wake_deadline,__ATOMIC_ACQUIRE);
        // Bring the shared entry-count line to this CPU before publishing it
        // to the retained firmware's memory reader.
        marble_system_sleep[8]=marble_system_sleep[8];
        publish_retained_sleep();
        // The legacy firmware mailbox is polled when present, and every
        // retained sleep also keeps a bounded recheck deadline so the boot CPU
        // can never park without a wake timer.
        const _Bool needs_mailbox_timer = native_resident_usb_needs_poll();
        uint64_t recheck_deadline = 0, armed_deadline = 0;
        uint64_t now;
        __asm__ volatile("mrs %0,cntvct_el0":"=r"(now));
        // Only defer a second WLAN interrupt within 750 microseconds of the
        // last WLAN wake. Let it remain pending in the GIC. No mask survives
        // a CPU resume.
        const uint64_t wifi_deadline = wifi_hold_until;
        _Bool wifi_deferred = wifi_batch_enabled && !needs_mailbox_timer &&
            now < wifi_deadline &&
            armcpu_spi_mask(MarbleWifiMsiInterrupt, 1) == 0;
        if (wifi_deferred) ++marble_wifi_retained_batch[0];
        __asm__ volatile("msr cntv_ctl_el0,%0\n\tisb"::"r"(2ULL):"memory");
        armcpu_clear_virtual_timer_pending();
        uint32_t wake_command=0;
        int standby=1;
        for(;;) {
            uint64_t irq;
            __asm__ volatile("mrs %0,cntvct_el0":"=r"(now));
            if (kernel_deadline && now >= kernel_deadline) {
                marble_system_sleep[3]=0x20000;break;
            }
            if (__atomic_load_n(&marble_wake_deadline,__ATOMIC_ACQUIRE) &&
                now >= __atomic_load_n(&marble_wake_deadline,__ATOMIC_ACQUIRE)) {
                marble_system_sleep[3]=0x20001;break;
            }
            if (wifi_deferred && now >= wifi_deadline) {
                armcpu_spi_mask(MarbleWifiMsiInterrupt, 0);
                wifi_deferred = 0;
                ++marble_wifi_retained_batch[1];
            }
            if (!recheck_deadline || now >= recheck_deadline) {
                recheck_deadline = now + frequency;
                ++marble_system_sleep_wait[3];
            }
            const uint64_t deadline = marble_retained_deadline(now, kernel_deadline,
                wifi_deferred, wifi_deadline, true, recheck_deadline,
                __atomic_load_n(&marble_wake_deadline,__ATOMIC_ACQUIRE));
            if (deadline != armed_deadline) {
                __asm__ volatile("msr cntv_ctl_el0,%0\n\tisb"::"r"(2ULL):"memory");
                armcpu_clear_virtual_timer_pending();
                if (deadline)
                    __asm__ volatile("msr cntv_cval_el0,%0\n\tmsr cntv_ctl_el0,%1\n\tisb"::"r"(deadline),"r"(1ULL):"memory");
                armed_deadline = deadline;
            }
            wake_command=native_resident_pending_wake_command();
            if(wake_command) {marble_system_sleep[3]=0x10000;break;}
            __asm__ volatile("mrs %0,icc_hppir1_el1":"=r"(irq));irq&=0xffffff;
            if(irq<1020 && irq!=27) {marble_system_sleep[3]=irq;break;}
            uint64_t before,after;
            __asm__ volatile("mrs %0,cntpct_el0":"=r"(before));
            if(standby) {
                const int status=marble_psci_cpu_suspend(MARBLE_PSCI_SUSPEND_APSS_OFF);
                ++marble_system_sleep_wait[0];marble_system_sleep_wait[2]=(uint64_t)(int64_t)status;
                __asm__ volatile("mrs %0,cntpct_el0":"=r"(after));
                if(status<0 || after-before<frequency/10000) {
                    standby=0;
                    ++marble_system_sleep[29];
                } else {
                    ++marble_system_sleep_wait[1];
                    ++marble_system_sleep[30];
                    marble_system_sleep[24]=MARBLE_PSCI_SUSPEND_APSS_OFF;
                }
            } else __asm__ volatile("dsb sy\n\twfi":::"memory");
            __asm__ volatile("mrs %0,icc_hppir1_el1":"=r"(irq));irq&=0xffffff;
            if(irq<1020 && irq!=27) {marble_system_sleep[3]=irq;break;}
            ++marble_system_sleep[6];
            if(!(marble_system_sleep[6]&1023)) {
                uint64_t value;
                __asm__ volatile("mrs %0,icc_rpr_el1":"=r"(value));marble_system_sleep_wait[4]=value;
                __asm__ volatile("mrs %0,icc_pmr_el1":"=r"(value));marble_system_sleep_wait[5]=value;
                __asm__ volatile("mrs %0,icc_hppir1_el1":"=r"(value));marble_system_sleep_wait[6]=value;
                __asm__ volatile("mrs %0,isr_el1":"=r"(value));marble_system_sleep_wait[7]=value;
            }
        }
        __asm__ volatile("msr cntv_ctl_el0,%0\n\tisb"::"r"(2ULL):"memory");
        if (wifi_deferred) {
            armcpu_spi_mask(MarbleWifiMsiInterrupt, 0);
            ++marble_wifi_retained_batch[2];
        }
        uint64_t end;__asm__ volatile("mrs %0,cntpct_el0":"=r"(end));
        native_marble_cpu_l3_sleep(0);
        const uint64_t reason=marble_system_sleep[3];
        // PMIC PON aggregate (513) and the ADSP charger-PD IPCC (261) can carry
        // a charger plug during suspend. Only set a lock-free pending flag here
        // because IRQs are disabled and secondary CPUs are parked; MarbleBattery
        // drains it from normal work-loop context after resume.
        if ((reason == 513 || reason == 261) && native_marble_battery_mark_wake)
            native_marble_battery_mark_wake();
        // The command is still pending while the XNU workers are parked.
        // Op 5, argument 1 pulses a key mask. Bit 1 is the side button.
        if (!wake_command) wake_command=native_resident_pending_wake_command();
        const _Bool host_power_key=(wake_command >> 24)==0x85 &&
            (wake_command & 0xfff)==1 && (wake_command & (2u << 12));
        // The TLMM interrupt is shared with other GPIO clients.
        const _Bool user_wake=reason==513 || native_marble_touch_wake((uint32_t)reason) || host_power_key;
        if (user_wake) wifi_hold_until = 0;
        else if (wifi_batch_enabled && reason == MarbleWifiMsiInterrupt) {
            __asm__ volatile("mrs %0,cntvct_el0":"=r"(now));
            wifi_hold_until = now + 3 * frequency / 4000;
        }
        __atomic_store_n(&retained_user_wake,user_wake,__ATOMIC_RELEASE);
        if (user_wake) ++marble_system_sleep[23];
        marble_system_sleep[5]=end-start;
        marble_system_sleep[16]+=end-start;
        if (reason==0 || reason==1 || reason==0x10000) ++marble_system_sleep[17];
        else if (reason>=173 && reason<181) ++marble_system_sleep[18]; // WLAN PCIe MSI
        else if (reason==240) ++marble_system_sleep[19]; // shared TLMM interrupt
        else if (reason==261) ++marble_system_sleep[20]; // ADSP/AOP IPCC
        else if (reason==513) ++marble_system_sleep[21]; // PMIC keys
        else if (reason==0x20000 || reason==0x20001) ++marble_system_sleep[26]; // deadline
        else ++marble_system_sleep[22];
        ++marble_system_sleep[2];marble_system_sleep[0]=3;
        publish_retained_sleep();
    }
resume_cpu:
    native_marble_cpu_idle(physical,0);
    __atomic_store_n(&retained_parked[cpu],0,__ATOMIC_RELEASE);
    arm_init_cpu(cdp,0);
    __builtin_unreachable();
}

/* IOCPU's public IOKit headers expose opaque processor handles. Keep the
 * native scheduler affinity operations in this private-layout translation unit. */
#include <kern/sched_prim.h>
void *native_marble_suspend_bind_boot(void);
void native_marble_suspend_restore_binding(void *);
void *native_marble_suspend_bind_boot(void)
{
    processor_t previous=thread_bind(master_processor);
    thread_block(THREAD_CONTINUE_NULL);
    return (void *)previous;
}
void native_marble_suspend_restore_binding(void *previous)
{
    thread_bind((processor_t)previous);
}
