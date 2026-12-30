/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#include "MarbleBattmgr.h"
#include "MarbleChargeAuth.inc"
_Static_assert(BmFields <= 32, "battery validity mask");

/* MiCode marble-s-oss drivers/power/supply/qti_battery_charger.c. */
static const struct {uint8_t opcode, property, slow;} kFields[BmFields] = {
    /* XM properties, matched against marble vendor_dlkm (see MarbleChargeAuth.inc). */
    [BmRealType] = {0x50, 0x07, 0},
    [BmAuthentic] = {0x50, 0x03, 0},
    [BmPdVerified] = {0x50, 0x15, 0},
    [BmGaugeRemaining] = {0x50, 0x82, 0},
    [BmGaugeFull] = {0x50, 0x83, 0},
    [BmGaugeSoh] = {0x50, 0x84, 1},
    [BmGaugeRsoc] = {0x50, 0x90, 0},
    [BmGaugeFast] = {0x50, 0x87, 0},
    [BmStatus] = {MARBLE_BATTMGR_OP_BATTERY_GET, 0, 0},
    [BmPresent] = {MARBLE_BATTMGR_OP_BATTERY_GET, 2, 0},
    [BmCapacity] = {MARBLE_BATTMGR_OP_BATTERY_GET, 4, 0},
    [BmVoltage] = {MARBLE_BATTMGR_OP_BATTERY_GET, 7, 0},
    [BmCurrent] = {MARBLE_BATTMGR_OP_BATTERY_GET, 9, 0},
    [BmTemperature] = {MARBLE_BATTMGR_OP_BATTERY_GET, 13, 0},
    [BmCharge] = {MARBLE_BATTMGR_OP_BATTERY_GET, 15, 0},
    [BmUsbOnline] = {MARBLE_BATTMGR_OP_USB_GET, 0, 0},
    [BmUsbType] = {MARBLE_BATTMGR_OP_USB_GET, 6, 0},
    [BmUsbVoltage] = {MARBLE_BATTMGR_OP_USB_GET, 1, 0},
    [BmUsbCurrent] = {MARBLE_BATTMGR_OP_USB_GET, 3, 0},
    [BmTimeToEmpty] = {MARBLE_BATTMGR_OP_BATTERY_GET, 21, 0},
    [BmTimeToFull] = {MARBLE_BATTMGR_OP_BATTERY_GET, 20, 0},
    [BmFull] = {MARBLE_BATTMGR_OP_BATTERY_GET, 18, 1},
    [BmDesign] = {MARBLE_BATTMGR_OP_BATTERY_GET, 17, 1},
    [BmCycles] = {MARBLE_BATTMGR_OP_BATTERY_GET, 16, 1},
    [BmUsbAdapter] = {MARBLE_BATTMGR_OP_USB_GET, 7, 0},
    [BmUsbLimit] = {MARBLE_BATTMGR_OP_USB_GET, 5, 0},
    [BmUsbMax] = {MARBLE_BATTMGR_OP_USB_GET, 4, 0},
    [BmChargeType] = {MARBLE_BATTMGR_OP_BATTERY_GET, 3, 0},
    [BmThermalLevel] = {MARBLE_BATTMGR_OP_BATTERY_GET, 10, 0},
    [BmChargeCurrent] = {MARBLE_BATTMGR_OP_BATTERY_GET, 12, 0},
    [BmUsbTypecCompliant] = {MARBLE_BATTMGR_OP_USB_GET, 12, 0},
};
#define NO_CYCLE 0xff

static void put32(uint8_t *p, uint32_t v) {p[0] = (uint8_t)v; p[1] = (uint8_t)(v >> 8); p[2] = (uint8_t)(v >> 16); p[3] = (uint8_t)(v >> 24);}
static uint32_t le32(const uint8_t *p) {return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;}
static void header(uint8_t *out, uint32_t opcode)
{
    put32(out, MARBLE_BATTMGR_OWNER);
    put32(out + 4, MARBLE_BATTMGR_TYPE_REQUEST);
    put32(out + 8, opcode);
}

void marble_battmgr_init(MarbleBattmgr *b)
{
    for (unsigned i = 0; i < sizeof *b; ++i) ((uint8_t *)b)[i] = 0;
    b->cursor = NO_CYCLE;
    b->last_timeout = -1;
    b->sdp_limit_ua = 500000;  /* Configured USB 2 SDP budget. */
    b->limit_port = -1;
    b->blank_acked = b->blank_pending = 2; /* neither panel state known */
}

uint32_t marble_battmgr_enable_request(uint8_t out[MARBLE_BATTMGR_ENABLE_BYTES])
{
    header(out, MARBLE_BATTMGR_OP_REQUEST_NOTIFICATION);
    put32(out + 4, MARBLE_BATTMGR_TYPE_NOTIFY);
    put32(out + 12, 0);    /* battery 0 */
    put32(out + 16, 0);    /* power state */
    put32(out + 20, 1);    /* low capacity notification threshold, percent */
    put32(out + 24, 100);  /* high */
    return MARBLE_BATTMGR_ENABLE_BYTES;
}

static void skip_to_wanted(MarbleBattmgr *b)
{
    while (b->cursor < BmFields && kFields[b->cursor].slow && !b->slow_due) b->cursor++;
}

static void advance(MarbleBattmgr *b)
{
    b->in_flight = 0;
    if (b->sample_only == 1) {
        b->cursor = BmFields;
    } else if (b->sample_only == 2) {
        /* Fast HUD power sample: battery V/I and USB V/I only. */
        static const uint8_t kPowerSeq[] = {BmVoltage, BmCurrent, BmUsbVoltage, BmUsbCurrent};
        uint8_t next = BmFields;
        for (unsigned i = 0; i + 1 < sizeof(kPowerSeq); ++i) {
            if (b->cursor == kPowerSeq[i]) { next = kPowerSeq[i + 1]; break; }
        }
        b->cursor = next;
    } else {
        b->cursor = b->cursor + 1;
    }
    skip_to_wanted(b);
}

void marble_battmgr_refresh(MarbleBattmgr *b, int slow)
{
    if (b->cursor != NO_CYCLE) {
        if (slow || !b->refresh_wanted) b->refresh_wanted = 1 + (slow != 0);
        return;
    }
    b->slow_due = slow || !(b->valid & (1u << BmFull));
    b->sample_only = 0;
    b->cycle_valid = 0;
    b->cursor = 0;
    b->in_flight = 0;
    skip_to_wanted(b);
}

void marble_battmgr_sample(MarbleBattmgr *b)
{
    if (b->cursor != NO_CYCLE) {b->sample_wanted = 1; return;}
    b->sample_wanted = 0;
    b->sample_only = 1;
    b->cycle_valid = 0;
    b->cursor = BmCurrent;
    b->in_flight = 0;
}

void marble_battmgr_sample_power(MarbleBattmgr *b)
{
    if (b->cursor != NO_CYCLE) {b->sample_wanted = 2; return;}
    b->sample_wanted = 0;
    b->sample_only = 2;
    b->cycle_valid = 0;
    b->cursor = BmVoltage;
    b->in_flight = 0;
}

/* Stock marble qti_battery_charger_main.ko, xm_batt_update_work and
 * notify_blankstate_changed_work. 0x59 reads the XM battery temperature
 * in deci-C. It is not a capacity or a temperature override. */
enum { XmUpdate = 0x59, XmBlank = 0x5a };
void marble_battmgr_monitor(MarbleBattmgr *b, int blank)
{
    if (b->blank_pending != !!blank) b->blank_failures = 0;
    b->blank_pending = !!blank;
    b->monitor_due = 1;
}

int marble_battmgr_thermal_sample(const MarbleBattmgr *b, int standard, uint64_t age_ms)
{
    /* The standard reading may be cached until the next integer SOC change.
     * Only a recent successful XM reading may tighten the existing caps. */
    if (!b->monitor_updates || b->monitor_failures || age_ms > 30000 ||
        b->monitor_temp < -400 || b->monitor_temp > 900) return standard;
    const int xm = b->monitor_temp * 10;
    return xm > standard ? xm : standard;
}

static void finish_monitor(MarbleBattmgr *b, int success, int32_t value)
{
    if (b->monitor_flight == XmBlank) {
        if (success) {
            b->blank_acked = b->blank_sent;
            b->blank_updates++;
            b->monitor_due = 1; /* read back after the final acknowledged edge */
            b->blank_failures = 0;
        } else {
            b->blank_acked = 2;
            if (b->blank_failures < 3) b->blank_failures++;
        }
    } else if (success) {
        b->monitor_temp = value;
        b->monitor_updates++;
        b->monitor_failures = 0;
    } else if (b->monitor_failures < 3) b->monitor_failures++;
    b->monitor_flight = 0;
}

static void check_limit(MarbleBattmgr *b);
uint32_t marble_battmgr_next(MarbleBattmgr *b, uint8_t out[MARBLE_BATTMGR_REQUEST_BYTES])
{
    if (b->in_flight || b->limit_in_flight || b->monitor_flight) return 0;
    if(b->limit_due)check_limit(b);
    if (b->limit_due) {
        header(out, MARBLE_BATTMGR_OP_USB_SET);
        put32(out + 12, 0);
        put32(out + 16, 5);  /* input current limit */
        put32(out + 20, b->limit_due);
        b->limit_in_flight = b->limit_due;
        b->limit_due = 0;
        b->limit_tries++;
        return MARBLE_BATTMGR_REQUEST_BYTES;
    }
    if (b->monitor_due) {
        /* Coalesce panel edges. A failed write waits for the next scheduled
         * update, never a retry from the reply or a DSP notification. */
        const int change = b->blank_pending != b->blank_acked && b->blank_failures < 3;
        b->monitor_due = 0;
        if (change || b->monitor_failures < 3) {
            b->monitor_flight = change ? XmBlank : XmUpdate;
            b->blank_sent = b->blank_pending;
            header(out, change ? Set : Get);
            put32(out + 12, 0);
            put32(out + 16, b->monitor_flight);
            put32(out + 20, change ? b->blank_sent : 0);
            return MARBLE_BATTMGR_REQUEST_BYTES;
        }
    }
    if (b->cursor == NO_CYCLE || b->cursor >= BmFields) return 0;
    header(out, kFields[b->cursor].opcode);
    put32(out + 12, 0);
    put32(out + 16, kFields[b->cursor].property);
    put32(out + 20, 0);
    b->in_flight = 1;
    return MARBLE_BATTMGR_REQUEST_BYTES;
}

/* The input current limit a port type gets from the host side: a standard port (SDP 1) the configured value, a charging downstream port
 * (CDP 3) its 1.5 A; others (dedicated chargers, Type-C current, PD contracts) are the firmware's own. */
static uint32_t wanted_limit(const MarbleBattmgr *b, int port)
{
    if(b->source_known && b->source_firmware_owned)return 0;
    const int typec=b->source_known &&
        (b->source_limit_ua==1500000u || b->source_limit_ua==3000000u);
    /* Only request the standard 1.5 A step with explicit Type-C Rp and DSP
     * compliance. A rounded current_max reading is not a valid SDP request. */
    const int compliant=(b->valid&(1u<<BmUsbTypecCompliant)) && b->value[BmUsbTypecCompliant]==1;
    if (port != 1 && port != 3) return 0;
    if(typec && compliant && !b->source_voltage_fault)return 1500000u;
    uint32_t want=b->source_known && b->source_limit_ua && !typec?b->source_limit_ua:
        port == 1 ? b->sdp_limit_ua : port == 3 ? 1500000u : 0u;
    if(typec && b->source_voltage_fault)want=500000u;
    if(want>500000u && (!(b->valid&(1u<<BmUsbMax)) || b->value[BmUsbMax]<=0))return 0;
    if((b->valid&(1u<<BmUsbMax)) && b->value[BmUsbMax]>0 && want>(uint32_t)b->value[BmUsbMax])
        want=(uint32_t)b->value[BmUsbMax];
    return want;
}

/* After a cycle: a set is due when the port wants a higher limit than the firmware reports, at most three tries per port type. */
static void check_limit(MarbleBattmgr *b)
{
    b->limit_due=0;
    if (!(b->valid & (1u << BmUsbOnline)) || !b->value[BmUsbOnline]) {
        b->limit_port = -1; b->limit_tries = 0; b->limit_due = 0;
        b->source_voltage_fault=0; b->source_voltage_low_count=0;
        return;
    }
    if(b->source_known && !b->source_voltage_fault && b->source_limit_ua>=1500000u &&
        (b->valid&(1u<<BmUsbVoltage)) && b->value[BmUsbVoltage]>0) {
        if (b->value[BmUsbVoltage] < 4500000) {
            if (++b->source_voltage_low_count >= 2u) {
                b->source_voltage_fault=1; b->limit_tries=0;
            }
        } else {
            b->source_voltage_low_count=0;
        }
    }
    const int port = (b->valid >> BmUsbAdapter) & 1 ? b->value[BmUsbAdapter] : (b->valid >> BmUsbType) & 1 ? b->value[BmUsbType] : 0;
    if (port != b->limit_port) {b->limit_port = port; b->limit_tries = 0;}
    const uint32_t want = wanted_limit(b, port);
    if (!want || b->limit_tries >= 3) return;
    if ((b->valid >> BmUsbLimit) & 1) {
        const int64_t current=b->value[BmUsbLimit],target=want;
        if(b->source_known) {
            const int64_t ceiling = (!b->source_voltage_fault && b->source_limit_ua > want)
                ? (int64_t)b->source_limit_ua : target;
            if(current>=target-100000 && current<=ceiling)return;
        } else if(current>=target-100000)return;
    }
    b->limit_due = want;
}

void marble_battmgr_source_budget(MarbleBattmgr *b,uint32_t known,uint32_t firmware_owned,uint32_t budget_ua)
{
    if(b->source_known==known && b->source_firmware_owned==firmware_owned && b->source_limit_ua==budget_ua)return;
    b->source_known=known;b->source_firmware_owned=firmware_owned;b->source_limit_ua=budget_ua;
    b->limit_tries=0;b->limit_due=0;
    check_limit(b);
}

/* Complete a refresh or current sample, then service queued work. */
static int finish(MarbleBattmgr *b)
{
    if (b->cursor == NO_CYCLE || b->cursor < BmFields) return BmAnswer;
    const int result = b->sample_only ? BmSampleDone : BmCycleDone;
    b->cursor = NO_CYCLE;
    if (!b->sample_only) {b->completed_valid = b->cycle_valid; b->cycles_done++; check_limit(b);}
    b->sample_only = 0;
    if (b->refresh_wanted) {
        const int slow = b->refresh_wanted == 2;
        b->refresh_wanted = 0;
        marble_battmgr_refresh(b, slow);
    } else if (b->sample_wanted == 1) {
        marble_battmgr_sample(b);
    } else if (b->sample_wanted == 2) {
        marble_battmgr_sample_power(b);
    }
    return result;
}

int marble_battmgr_timeout(MarbleBattmgr *b)
{
    if (b->monitor_flight) {
        b->timeouts++;
        finish_monitor(b, 0, 0);
        return BmAnswer;
    }
    if (b->limit_in_flight) {b->limit_in_flight = 0; b->limit_result = -60; b->timeouts++; return BmAnswer;}
    if (b->cursor == NO_CYCLE || !b->in_flight) return BmAnswer;
    b->timeouts++;
    b->last_timeout = b->cursor;
    if (++b->field_errors[b->cursor] >= 3u) b->valid &= ~(1u << b->cursor);
    advance(b);
    return finish(b);
}

int marble_battmgr_receive(MarbleBattmgr *b, const uint8_t *data, uint32_t length)
{
    if (length < 12 || le32(data) != MARBLE_BATTMGR_OWNER) {b->ignored++; return BmIgnored;}
    const uint32_t type = le32(data + 4), opcode = le32(data + 8);
    if (opcode == MARBLE_BATTMGR_OP_NOTIFICATION && type == MARBLE_BATTMGR_TYPE_NOTIFY && length >= 16) {
        b->notifications++;
        marble_battmgr_refresh(b, 0);
        return BmNotified;
    }
    if (opcode == MARBLE_BATTMGR_OP_REQUEST_NOTIFICATION &&
        (type == MARBLE_BATTMGR_TYPE_REQUEST || type == MARBLE_BATTMGR_TYPE_NOTIFY)) {
        b->enabled = 1;
        return BmEnabled;
    }
    if (type != MARBLE_BATTMGR_TYPE_REQUEST) {b->ignored++; return BmIgnored;}
    if (b->monitor_flight) {
        if (length != 24 || opcode != (b->monitor_flight == XmBlank ? Set : Get) ||
            le32(data + 12) != b->monitor_flight) {b->ignored++; return BmIgnored;}
        const int ok = le32(data + 20) == 0;
        if (!ok) b->errors++;
        b->responses++;
        finish_monitor(b, ok, (int32_t)le32(data + 16));
        return BmAnswer;
    }
    if (opcode == MARBLE_BATTMGR_OP_USB_SET) {
        if (!b->limit_in_flight || length < 24 || le32(data + 12) != 5) {b->ignored++; return BmIgnored;}
        b->limit_result = (int32_t)le32(data + 20);
        if (!b->limit_result) b->limit_sets++;
        b->limit_in_flight = 0;
        marble_battmgr_refresh(b, 0);  /* read the limit back */
        return BmAnswer;
    }
    if (b->cursor == NO_CYCLE || b->cursor >= BmFields || !b->in_flight || length < 24) {b->ignored++; return BmIgnored;}
    const uint32_t property = le32(data + 12), value = le32(data + 16), result = le32(data + 20);
    if (opcode != kFields[b->cursor].opcode || property != kFields[b->cursor].property) {b->ignored++; return BmIgnored;}
    b->responses++;
    if (result) {
        b->errors++;
        if (++b->field_errors[b->cursor] >= 3u) b->valid &= ~(1u << b->cursor);
    } else {
        b->field_errors[b->cursor] = 0u;
        b->value[b->cursor] = (int32_t)value;
        b->valid |= 1u << b->cursor;
        b->cycle_valid |= 1u << b->cursor;
    }
    advance(b);
    return finish(b);
}

/* POWER_SUPPLY_USB_TYPE (unknown 0, SDP 1, DCP 2, CDP 3, ACA 4, C 5, PD 6, PD_DRP 7, PD_PPS 8) to the kIOPSFamilyCode values (the
 * USB family's error space, 0xe0004000 + n: host 0, dedicated charging port 4, downstream charging port 5, unknown 7, Type-C 9, PD 10). */
static uint32_t family(int type)
{
    switch (type) {
    case 1: return 0xe0004000u;
    case 2: return 0xe0004004u;
    case 3: return 0xe0004005u;
    case 5: return 0xe0004009u;
    case 6: case 7: case 8: return 0xe000400au;
    default: return 0xe0004007u;
    }
}

void marble_battmgr_snapshot(const MarbleBattmgr *b, MarbleBatterySnapshot *s)
{
#define HAS(f) ((b->valid >> (f)) & 1u)
#define V(f) (b->value[(f)])
    const int status = HAS(BmStatus) ? V(BmStatus) : 0;  /* POWER_SUPPLY_STATUS: 1 charging, 2 discharging, 3 not charging, 4 full */
    s->external_known = HAS(BmUsbOnline);
    s->status_known = HAS(BmStatus);
    s->present = HAS(BmPresent) ? V(BmPresent) != 0 : HAS(BmCapacity);
    s->external = HAS(BmUsbOnline) && V(BmUsbOnline) != 0;
    /* Stock battery_psy_get_prop divides by 100, without rounding up.
     * Preserve the firmware's low-charge reserve and measured zero. */
    s->charge_known = HAS(BmCapacity) && V(BmCapacity) >= 0 && V(BmCapacity) <= 10000;
    s->percent = s->charge_known ? V(BmCapacity) / 100 : 0;
    s->voltage_mv = HAS(BmVoltage) ? V(BmVoltage) / 1000 : 0;
    s->current_ma = HAS(BmCurrent) ? -(V(BmCurrent) / 1000) : 0;
    /* The DSP can report Charging even while a weak supply leaves the cell discharging. */
    s->charging = s->external && HAS(BmCurrent) && (status == 1 || status == 0) && s->current_ma > 0;
    s->fully_charged = s->external && (status == 4);
    s->critical = s->present && !s->external && s->percent <= 2;
    /* -40 to 90 C; the firmware answers a fixed out-of-range value when it has no reading */
    s->temperature_valid = HAS(BmTemperature) && V(BmTemperature) >= -4000 && V(BmTemperature) <= 9000;
    s->temperature = s->temperature_valid ? V(BmTemperature) : 0;
    s->raw_mah = HAS(BmCharge) ? V(BmCharge) : 0;
    s->full_mah = HAS(BmFull) ? V(BmFull) / 1000 : 0;
    s->design_mah = HAS(BmDesign) ? V(BmDesign) / 1000 : 0;
    s->cycles = HAS(BmCycles) ? V(BmCycles) : 0;
    /* The gauge reports times in seconds, and a negative or huge value when it has none. */
    s->time_to_empty_min = HAS(BmTimeToEmpty) && V(BmTimeToEmpty) > 0 && V(BmTimeToEmpty) != 0xffff && V(BmTimeToEmpty) < 100 * 3600 ? V(BmTimeToEmpty) / 60 : -1;
    s->time_to_full_min = HAS(BmTimeToFull) && V(BmTimeToFull) > 0 && V(BmTimeToFull) != 0xffff && V(BmTimeToFull) < 100 * 3600 ? V(BmTimeToFull) / 60 : -1;
    if (s->external) {
        const int port = (HAS(BmUsbAdapter) && V(BmUsbAdapter) > 0) ? V(BmUsbAdapter)
                       : HAS(BmUsbType) ? V(BmUsbType) : 0;
        s->adapter_family = family(port);
        s->adapter_mv = HAS(BmUsbVoltage) ? V(BmUsbVoltage) / 1000 : 0;
        s->adapter_ma = HAS(BmUsbCurrent) ? V(BmUsbCurrent) / 1000 : 0;
        if (s->adapter_mv < 0) s->adapter_mv = 0;
        if (s->adapter_ma < 0) s->adapter_ma = 0;
        s->adapter_watts = (int)(((int64_t)s->adapter_mv * s->adapter_ma + 500000) / 1000000);
        if ((s->adapter_family == 0xe0004000u || s->adapter_family == 0xe0004007u) &&
            (s->adapter_mv >= 6000 || s->adapter_watts >= 10)) {
            s->adapter_family = 0xe0004004u;
        }
    } else {
        s->adapter_family = 0;
        s->adapter_mv = s->adapter_ma = s->adapter_watts = 0;
    }
#undef HAS
#undef V
}
