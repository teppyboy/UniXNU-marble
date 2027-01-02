// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "../MarbleBattmgr.h"
#include "../MarbleSchedPolicy.h"
static uint32_t get(const uint8_t *p) {return p[0]|(uint32_t)p[1]<<8|(uint32_t)p[2]<<16|(uint32_t)p[3]<<24;}
static void put(uint8_t *p,uint32_t v) {for(unsigned i=0;i<4;i++)p[i]=(uint8_t)(v>>(8*i));}
static int32_t battery[22]={1,1,1,3,7300,100,4000000,4010000,4460000,-448000,2000000,16,2000000,3840,2,3022,419,5000000,4140000,0,600,65535};
static int32_t usb[13]={1,5090000,5000000,503000,500000,100000,1,1,[12]=1};
static unsigned writes;
static void cycle(MarbleBattmgr *b) {
    uint8_t q[24],r[24];
    for(unsigned n=0;n<200;n++) {
        unsigned size=marble_battmgr_next(b,q);
        if(!size)return;
        assert(size==24 && get(q)==32778 && get(q+4)==1 && get(q+12)==0);
        unsigned opcode=get(q+8),property=get(q+16);
        memcpy(r,q,12);put(r+12,property);put(r+20,0);
        if(opcode==0x30) {assert(property<22);put(r+16,(uint32_t)battery[property]);}
        else if(opcode==0x50) {assert(property<=0x90);put(r+16,property==0x84?88:0);}
        else if(opcode==0x32) {assert(property<8 || property==12);put(r+16,(uint32_t)usb[property]);}
        else {assert(opcode==0x33 && property==5);assert(usb[0]);usb[5]=(int32_t)get(q+20);writes++;put(r+16,0);}
        assert(marble_battmgr_receive(b,r,24)!=BmIgnored);
    }
    assert(!"refresh did not terminate");
}
static void monitor_test(void) {
    MarbleBattmgr b;
    marble_battmgr_init(&b);
    uint8_t q[24],r[24]={0};
    put(r,32778);put(r+4,1);
    marble_battmgr_monitor(&b,0);
    marble_battmgr_refresh(&b,1);
    assert(marble_battmgr_next(&b,q)==24 && get(q+8)==0x51 && get(q+16)==0x5a && get(q+20)==0);
    assert(!marble_battmgr_next(&b,q));
    // A screen edge and a battery notification can arrive during the write.
    marble_battmgr_monitor(&b,1);
    put(r+4,2);put(r+8,7);
    assert(marble_battmgr_receive(&b,r,16)==BmNotified);
    put(r+4,1);put(r+8,0x51);put(r+12,0x59);
    assert(marble_battmgr_receive(&b,r,24)==BmIgnored);
    put(r+12,0x5a);
    assert(marble_battmgr_receive(&b,r,24)==BmAnswer);
    assert(marble_battmgr_next(&b,q)==24 && get(q+16)==0x5a && get(q+20)==1);
    assert(marble_battmgr_receive(&b,r,24)==BmAnswer);
    assert(marble_battmgr_next(&b,q)==24 && get(q+8)==0x50 && get(q+16)==0x59 && !get(q+20));
    put(r+8,0x50);put(r+12,0x59);put(r+16,403);
    assert(marble_battmgr_receive(&b,r,24)==BmAnswer);
    assert(b.blank_acked==1 && b.blank_updates==2 && b.monitor_updates==1 && b.monitor_temp==403);
    cycle(&b);
    assert(b.cycles_done==2 && !b.monitor_flight && !b.monitor_due);
    assert(marble_battmgr_thermal_sample(&b,3900,15000)==4030);
    assert(marble_battmgr_thermal_sample(&b,4100,15000)==4100);
    assert(marble_battmgr_thermal_sample(&b,3900,30001)==3900);
    b.monitor_temp=INT32_MAX;
    assert(marble_battmgr_thermal_sample(&b,3900,1)==3900);
    b.monitor_temp=403;
    for(unsigned i=0;i<3;++i) {
        marble_battmgr_monitor(&b,1);
        assert(marble_battmgr_next(&b,q)==24 && get(q+16)==0x59);
        assert(marble_battmgr_timeout(&b)==BmAnswer);
        assert(marble_battmgr_thermal_sample(&b,3900,100)==3900);
        assert(!marble_battmgr_next(&b,q));
    }
    marble_battmgr_monitor(&b,1);
    assert(!marble_battmgr_next(&b,q));
    marble_battmgr_monitor(&b,0);
    assert(marble_battmgr_next(&b,q)==24 && get(q+16)==0x5a);
    marble_battmgr_timeout(&b);
    assert(!marble_battmgr_next(&b,q));
    marble_battmgr_refresh(&b,0);
    cycle(&b);
    assert(b.cycles_done==3 && b.blank_acked==2);
    MarbleBatterySnapshot s;
    b.value[BmCapacity]=9399;marble_battmgr_snapshot(&b,&s);
    assert(s.charge_known && s.percent==93);
    b.value[BmCapacity]=0;marble_battmgr_snapshot(&b,&s);
    assert(s.charge_known && !s.percent);
    b.value[BmCapacity]=INT32_MAX;marble_battmgr_snapshot(&b,&s);
    assert(!s.charge_known);
}
static int governor(const MarbleBattmgr *b, uint64_t age) {
    MarbleBatterySnapshot s;
    marble_battmgr_snapshot(b,&s);
    return marble_battmgr_governor(b,&s,age);
}
static void disconnect_test(void) {
    MarbleBattmgr b;
    marble_battmgr_init(&b);
    marble_battmgr_refresh(&b,1);cycle(&b);
    assert(governor(&b,0)==3840);
    marble_battmgr_init(&b);
    for (unsigned age=0;age<=31000;age+=31000) {
        int t=governor(&b,age);
        assert(marble_skin_domain_cap_khz(1,t,2400000)==1113600);
        assert(marble_skin_domain_cap_khz(2,t,2400000)==marble_prime_parity_khz(1113600));
        assert(marble_skin_gpu_cap_level(t,0,1)==3);
    }
    marble_battmgr_refresh(&b,1);
    assert(governor(&b,31000)==5000);
    battery[13]=4900;cycle(&b);
    assert(governor(&b,0)==4900);
    b.completed_valid &= ~(1u<<BmTemperature);
    assert(marble_skin_domain_cap_khz(1,governor(&b,0),2400000)==1113600);
    battery[13]=3840;marble_battmgr_refresh(&b,0);cycle(&b);
    assert(governor(&b,0)==3840);
}
static void thermal_policy_test(void) {
    const int32_t ok[5] = {30000, 45000, 50000, 35000, 30000};
    struct marble_thermal_safety_state st;
    memset(&st, 0, sizeof st);
    assert(marble_thermal_safety_step(&st, 1, ok) == 0);
    assert(!st.sensor_fault && st.zone_valid_mask == 0x1f && st.zone_fault_mask == 0);
    assert(st.peak_mc == 50000 && st.hottest_zone == 2);
    const int32_t cooler[5] = {30000, 40000, 42000, 35000, 30000};
    marble_thermal_safety_step(&st, 1, cooler);
    assert(st.peak_mc == 50000); // latched boot maximum, not last sample

    // Emergency latch at 110 C, clear below 100 C.
    int32_t hot[5] = {30000, 110000, 30000, 30000, 30000};
    marble_thermal_safety_step(&st, 1, hot);
    assert(st.emerg_latch[1] == 1 && st.emerg_latch[0] == 0);
    hot[1] = 99000;
    marble_thermal_safety_step(&st, 1, hot);
    assert(st.emerg_latch[1] == 0);

    // Sustained 115 C shutdown confirmation.
    int32_t crit[5] = {30000, 30000, 115000, 30000, 30000};
    memset(&st, 0, sizeof st);
    for (unsigned i = 0; i < MARBLE_THERM_CRIT_SAMPLES; ++i)
        assert(marble_thermal_safety_step(&st, 1, crit) == (i + 1u == MARBLE_THERM_CRIT_SAMPLES));
    assert(st.crit_streak == MARBLE_THERM_CRIT_SAMPLES && st.shutdown_triggered);

    // Out-of-bounds and not-ready sensors fault immediately.
    int32_t oob[5] = {30000, 200000, 30000, 30000, 30000};
    memset(&st, 0, sizeof st);
    marble_thermal_safety_step(&st, 1, oob);
    assert(st.sensor_fault);
    memset(&st, 0, sizeof st);
    marble_thermal_safety_step(&st, 0, ok);
    assert(st.sensor_fault);

    // Partial TSENS loss: d1=NONE for N consecutive polls raises sensor_fault.
    int32_t lost[5] = {30000, MARBLE_THERM_NONE, 40000, 35000, 30000};
    memset(&st, 0, sizeof st);
    for (unsigned i = 0; i < MARBLE_THERM_STALE_MAX_TICKS; ++i) {
        marble_thermal_safety_step(&st, 1, lost);
        if (i + 1u < MARBLE_THERM_STALE_MAX_TICKS) assert(!st.sensor_fault);
    }
    assert(st.sensor_fault && (st.zone_fault_mask & (1u << 1)));
    assert((st.zone_valid_mask & (1u << 1)) == 0 && (st.zone_valid_mask & (1u << 0)));
    marble_thermal_safety_step(&st, 1, ok);
    assert(!st.sensor_fault && st.zone_fault_mask == 0 && st.zone_missing[1] == 0);

    // marble_thermal_any_hot
    const int32_t cool5[5] = {30000, 30000, 30000, 30000, 30000};
    assert(!marble_thermal_any_hot(cool5, 0));
    assert(marble_thermal_any_hot(cool5, 1));
    const int32_t hcpu[5] = {85000, 30000, 30000, 30000, 30000};
    assert(marble_thermal_any_hot(hcpu, 0));
    const int32_t hgpu[5] = {30000, 30000, 30000, 90000, 30000};
    assert(marble_thermal_any_hot(hgpu, 0));
    const int32_t hddr[5] = {30000, 30000, 30000, 30000, 85000};
    assert(marble_thermal_any_hot(hddr, 0));
    const int32_t none5[5] = {MARBLE_THERM_NONE, MARBLE_THERM_NONE, MARBLE_THERM_NONE, MARBLE_THERM_NONE, MARBLE_THERM_NONE};
    assert(!marble_thermal_any_hot(none5, 0));

    // Domain ceiling curves.
    assert(marble_thermal_domain_cap_pct_ex(0, 90000, MARBLE_THERM_NONE, 0, 0, 0) == 89);
    assert(marble_thermal_domain_cap_pct_ex(0, 94000, MARBLE_THERM_NONE, 0, 0, 0) == 83);
    assert(marble_thermal_domain_cap_pct_ex(0, 98000, MARBLE_THERM_NONE, 0, 0, 0) == 73);
    assert(marble_thermal_domain_cap_pct_ex(0, 104000, MARBLE_THERM_NONE, 0, 0, 0) == 50);
    assert(marble_thermal_domain_cap_pct_ex(0, 110000, MARBLE_THERM_NONE, 0, 0, 0) == 25);
    assert(marble_thermal_domain_cap_pct_ex(1, 85000, MARBLE_THERM_NONE, 0, 0, 0) == 100);
    assert(marble_thermal_domain_cap_pct_ex(1, 90000, MARBLE_THERM_NONE, 0, 0, 0) == 65);
    assert(marble_thermal_domain_cap_pct_ex(1, 95000, MARBLE_THERM_NONE, 0, 0, 0) == 55);
    assert(marble_thermal_domain_cap_pct_ex(1, 106000, MARBLE_THERM_NONE, 0, 0, 0) == 50);
    assert(marble_thermal_domain_cap_pct_ex(2, 82000, MARBLE_THERM_NONE, 0, 0, 0) == 100);
    assert(marble_thermal_domain_cap_pct_ex(2, 89000, MARBLE_THERM_NONE, 0, 0, 0) == 58);
    assert(marble_thermal_domain_cap_pct_ex(2, 92000, MARBLE_THERM_NONE, 0, 0, 0) == 50);
    assert(marble_thermal_domain_cap_pct_ex(2, 105000, MARBLE_THERM_NONE, 0, 0, 0) == 40);
    assert(marble_thermal_domain_cap_pct_ex(2, 110000, MARBLE_THERM_NONE, 0, 0, 0) == 15);
    assert(marble_thermal_domain_cap_pct_ex(1, 86000, MARBLE_THERM_NONE, 1, 0, 0) == 85);
    assert(marble_thermal_domain_cap_pct_ex(1, MARBLE_THERM_NONE, MARBLE_THERM_NONE, 0, 0, 1) == 50);
    assert(marble_thermal_domain_cap_pct_ex(2, MARBLE_THERM_NONE, MARBLE_THERM_NONE, 0, 0, 1) == 40);
    assert(marble_thermal_domain_cap_pct_ex(0, MARBLE_THERM_NONE, MARBLE_THERM_NONE, 0, 0, 1) == 66);
    assert(marble_thermal_domain_cap_pct_ex(0, 30000, MARBLE_THERM_NONE, 0, 1, 0) == 25);

    // Per-cluster DVFS target table.
    const uint32_t khz[8] = {300000, 500000, 800000, 1209600, 1440000, 1766400, 2400000, 2707200};
    assert(marble_cluster_target_index_ex(khz, 8, 0, 0, 0, 7, 0) == 0);
    assert(marble_cluster_target_index_ex(khz, 8, 0, 0, 880, 7, 0) == 3); // hispeed jump
    assert(marble_cluster_target_index_ex(khz, 8, 0, 3, 400, 7, 0) == 2);
    assert(marble_cluster_target_index_ex(khz, 8, 1, 3, 500, 7, 0) == 2);
    assert(marble_cluster_target_index_ex(khz, 8, 1, 3, 800, 7, 0) == 4); // efficiency knee
    assert(marble_cluster_target_index_ex(khz, 8, 2, 0, 900, 7, 0) == 5); // hispeed jump
    assert(marble_cluster_target_index_ex(khz, 8, 2, 3, 500, 7, 0) == 2);

    // L3 target index.
    assert(marble_l3_target_index(8, MARBLE_L3_MIN, 700, 1, 400, 0) == 0);
    assert(marble_l3_target_index(8, MARBLE_L3_ADAPTIVE, 700, 0, 0, 0) == 4);
    assert(marble_l3_target_index(8, MARBLE_L3_ADAPTIVE, 400, 0, 0, 0) == 3);
    assert(marble_l3_target_index(8, MARBLE_L3_ADAPTIVE, 100, 0, 0, 0) == 0);
    assert(marble_l3_target_index(8, MARBLE_L3_MAX, 0, 1, 0, 0) == 7);
    assert(marble_l3_target_index(8, MARBLE_L3_MAX, 350, 0, 0, 0) == 4);
    assert(marble_l3_target_index(8, MARBLE_L3_MAX, 200, 0, 0, 0) == 3);
    assert(marble_l3_target_index(8, MARBLE_L3_MAX, 100, 0, 0, 1) == 0);
    assert(marble_l3_target_index(8, MARBLE_L3_MAX, 150, 0, 0, 1) == 2);

    // Bright-screen quiet detector.
    struct marble_quiet_state q;
    memset(&q, 0, sizeof q);
    assert(marble_bright_quiet_step(&q, 100000000ull, 1, 0, 10, 100, 200) == 0);
    assert(marble_bright_quiet_step(&q, 100000000ull, 1, 0, 10, 100, 200) == 1);
    assert(marble_bright_quiet_step(&q, 100000000ull, 1, 1, 10, 100, 200) == 0 && q.quiet_ns == 0);
}

static void fallback_parity_test(void) {
    // CPU and GPU must select the same thermal tier in the pre-publish window.
    struct { int32_t bat, flags, eff; uint32_t big_cap; unsigned gpu_level; } cases[] = {
        {0,    0,  5000, 1113600, 3},
        {5000, 0,  5000, 1113600, 3},
        {5000, 32, 5000, 1113600, 3},
        {3000, 32, 3000, 2400000, 7},
        {3000, 0,  3000, 2400000, 7},
    };
    for (unsigned i = 0; i < sizeof cases / sizeof cases[0]; ++i) {
        const int32_t eff = marble_effective_bat_c100(cases[i].bat, cases[i].flags);
        assert(eff == cases[i].eff);
        assert(marble_skin_domain_cap_khz(1, eff, 2400000) == cases[i].big_cap);
        assert(marble_skin_gpu_cap_level(eff, 0, 1) == cases[i].gpu_level);
    }
}

int main(void) {
    thermal_policy_test();
    fallback_parity_test();
    MarbleBattmgr b;MarbleBatterySnapshot s;uint8_t q[24],r[24]={0};
    marble_battmgr_init(&b);marble_battmgr_refresh(&b,1);cycle(&b);marble_battmgr_snapshot(&b,&s);
    assert(s.present && s.external && s.charging && !s.fully_charged);
    assert(s.percent==73 && s.voltage_mv==4010 && s.current_ma==448 && s.temperature==3840);
    assert(s.raw_mah==3022 && s.full_mah==4140 && s.design_mah==5000 && s.cycles==419);
    assert(writes==1 && usb[5]==500000 && b.limit_sets==1);
    battery[4]=10000;marble_battmgr_refresh(&b,0);cycle(&b);marble_battmgr_snapshot(&b,&s);assert(!s.fully_charged);
    battery[0]=4;marble_battmgr_refresh(&b,0);cycle(&b);marble_battmgr_snapshot(&b,&s);assert(s.fully_charged && !s.charging);
    usb[0]=0;usb[5]=100000;battery[0]=2;battery[9]=620000;
    marble_battmgr_refresh(&b,0);cycle(&b);marble_battmgr_snapshot(&b,&s);
    assert(!s.external && !s.charging && s.current_ma==-620 && writes==1);
    usb[0]=1;battery[0]=1;marble_battmgr_refresh(&b,0);cycle(&b);assert(writes==2);
    marble_battmgr_snapshot(&b,&s);assert(s.external && !s.charging && s.current_ma==-620);
    assert(b.value[BmGaugeSoh]==88);
    usb[7]=2;usb[6]=2;usb[5]=100000;marble_battmgr_refresh(&b,0);cycle(&b);assert(writes==2);
    marble_battmgr_refresh(&b,0);assert(marble_battmgr_next(&b,q)==24);
    put(r,32778);put(r+4,1);put(r+8,0x30);put(r+12,99);assert(marble_battmgr_receive(&b,r,24)==BmIgnored);
    assert(b.in_flight);marble_battmgr_timeout(&b);assert((b.valid&(1u<<BmStatus)));cycle(&b);assert(b.timeouts==1);
    marble_battmgr_refresh(&b,0);assert(marble_battmgr_next(&b,q)==24);marble_battmgr_timeout(&b);assert((b.valid&(1u<<BmStatus)));cycle(&b);
    marble_battmgr_refresh(&b,0);assert(marble_battmgr_next(&b,q)==24);marble_battmgr_timeout(&b);assert(!(b.valid&(1u<<BmStatus)));
    marble_battmgr_snapshot(&b,&s);assert(!s.status_known && s.external_known);cycle(&b);
    marble_battmgr_refresh(&b,0);cycle(&b);
    marble_battmgr_snapshot(&b,&s);assert(s.status_known && s.external_known);
    put(r+8,7);put(r+4,1);assert(marble_battmgr_receive(&b,r,16)==BmIgnored);
    put(r+4,2);assert(marble_battmgr_receive(&b,r,12)==BmIgnored);assert(marble_battmgr_receive(&b,r,16)==BmNotified);
    cycle(&b);assert(b.notifications==1);
    monitor_test();
    disconnect_test();
    puts("battery protocol, units, current limits, disconnect, timeout: passed");
    puts("thermal safety, partial TSENS loss, fallback parity, DVFS/L3/quiet tables: passed");
    return 0;
}
