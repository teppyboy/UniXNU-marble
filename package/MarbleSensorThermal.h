// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

namespace MarbleSensorThermal {
// Every thermal zone in firmware/inputs/marble_live.dts whose
// thermal-sensors phandle is a local TSENS controller:
//   0x5d = tsens0@c263000 (controller 0, MarbleCpu.cpp gTsens tmMap[0])
//   0x6b = tsens1@c265000 (controller 1, MarbleCpu.cpp gTsens tmMap[1])
// The remaining 49 zones use qmi-ts-sensors (0x5c, remote QMI), adc-tm
// (0x60d, PMIC ADC), BCL (0x5e0/0x5e8) or composite PMIC die sensors and are
// not readable through the AP TSENS block.
struct Zone {
    const char *name;
    uint16_t dts_line;  // start of the zone node in marble_live.dts
    uint8_t controller;
    uint8_t channel;
};

static constexpr Zone kZones[] = {
    {"aoss-0", 7614, 0, 0},   // thermal-sensors = <0x5d 0x00> at line 7617
    {"cpuss-0", 7635, 0, 1},  // thermal-sensors = <0x5d 0x01> at line 7638
    {"cpuss-1", 7656, 0, 2},  // thermal-sensors = <0x5d 0x02> at line 7659
    {"cpuss-2", 7677, 0, 3},  // thermal-sensors = <0x5d 0x03> at line 7680
    {"cpuss-3", 7698, 0, 4},  // thermal-sensors = <0x5d 0x04> at line 7701
    {"cpu-1-0", 7719, 0, 5},  // thermal-sensors = <0x5d 0x05> at line 7722
    {"cpu-1-1", 7753, 0, 6},  // thermal-sensors = <0x5d 0x06> at line 7756
    {"cpu-1-2", 7787, 0, 7},  // thermal-sensors = <0x5d 0x07> at line 7790
    {"cpu-1-3", 7829, 0, 8},  // thermal-sensors = <0x5d 0x08> at line 7832
    {"cpu-1-4", 7871, 0, 9},  // thermal-sensors = <0x5d 0x09> at line 7874
    {"cpu-1-5", 7913, 0, 10}, // thermal-sensors = <0x5d 0x0a> at line 7916
    {"cpu-1-6", 7955, 0, 11}, // thermal-sensors = <0x5d 0x0b> at line 7958
    {"cpu-1-7", 7997, 0, 12}, // thermal-sensors = <0x5d 0x0c> at line 8000
    {"cpu-1-8", 8039, 0, 13}, // thermal-sensors = <0x5d 0x0d> at line 8042
    {"gpuss-0", 8081, 0, 14}, // thermal-sensors = <0x5d 0x0e> at line 8084
    {"gpuss-1", 8123, 0, 15}, // thermal-sensors = <0x5d 0x0f> at line 8126
    {"aoss-1", 8165, 1, 0},   // thermal-sensors = <0x6b 0x00> at line 8168
    {"cpu-0-0", 8186, 1, 1},  // thermal-sensors = <0x6b 0x01> at line 8189
    {"cpu-0-1", 8228, 1, 2},  // thermal-sensors = <0x6b 0x02> at line 8231
    {"cpu-0-2", 8270, 1, 3},  // thermal-sensors = <0x6b 0x03> at line 8273
    {"cpu-0-3", 8312, 1, 4},  // thermal-sensors = <0x6b 0x04> at line 8315
    {"nspss-0", 8354, 1, 5},  // thermal-sensors = <0x6b 0x05> at line 8357
    {"nspss-1", 8396, 1, 6},  // thermal-sensors = <0x6b 0x06> at line 8399
    {"nspss-2", 8438, 1, 7},  // thermal-sensors = <0x6b 0x07> at line 8441
    {"video", 8480, 1, 8},    // thermal-sensors = <0x6b 0x08> at line 8483
    {"ddr", 8501, 1, 9},      // thermal-sensors = <0x6b 0x09> at line 8504
    {"mdmss-0", 8547, 1, 10}, // thermal-sensors = <0x6b 0x0a> at line 8550
    {"mdmss-1", 8610, 1, 11}, // thermal-sensors = <0x6b 0x0b> at line 8613
    {"mdmss-2", 8673, 1, 12}, // thermal-sensors = <0x6b 0x0c> at line 8676
    {"mdmss-3", 8736, 1, 13}, // thermal-sensors = <0x6b 0x0d> at line 8739
    {"camera-0", 8799, 1, 14}, // thermal-sensors = <0x6b 0x0e> at line 8802
    {"camera-1", 8820, 1, 15}, // thermal-sensors = <0x6b 0x0f> at line 8823
};
static constexpr unsigned ZoneCount = sizeof(kZones) / sizeof(kZones[0]);
static constexpr int32_t Invalid = -2147483647 - 1;

inline int find(const char *name) {
    if (!name) return -1;
    for (unsigned i = 0; i < ZoneCount; ++i) {
        const char *a = kZones[i].name, *b = name;
        while (*a && *a == *b) { ++a; ++b; }
        if (!*a && !*b) return int(i);
    }
    return -1;
}

// read(controller, channel) returns millidegrees C or Invalid. The helper keeps
// the DTS table the single source of truth for every local TSENS zone.
inline void read(int32_t out[ZoneCount], int32_t (*read)(unsigned, unsigned)) {
    for (unsigned i = 0; i < ZoneCount; ++i) {
        out[i] = read ? read(kZones[i].controller, kZones[i].channel) : Invalid;
    }
}
}
