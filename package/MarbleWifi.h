// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

enum { MarbleWifiMsiInterrupt = 173 };
#ifdef __cplusplus
extern "C" {
#endif
// marble-wifi=1 surveys clock/pin handoff; =2 powers PCIe0 and identifies the endpoint.
void marble_wifi_start(void);
void marble_wifi_wake(void);
void marble_wifi_command_wake(void);
void marble_wifi_net_start(const uint8_t mac[6]);
void marble_wifi_net_display_wake(void);
unsigned marble_wifi_report(char *, unsigned);
// stage, errno, rail mask, TCS status, GDSC, halted branches, PHY, LTSSM,
// link, vendor/device, subsystem, BAR0, BAR bytes, SoC version, subversion,
// MHI version, MHI status, BHI offset, BHI environment, PCI command,
// WLAN pin, PERST pin, capability pointer, requested stage.
extern volatile uint32_t native_marble_wifi_stats[24];
#ifdef __cplusplus
}

namespace marble_wifi {
// Apple80211 authentication upper bits and pairwise cipher values.
enum : uint32_t { kAuthNone = 0, kAuthWpaPsk = 1u << 1, kAuthWpa2Psk = 1u << 3, kAuthSha256Psk = 1u << 10, kAuthWpa3Sae = 1u << 12 };
enum : uint32_t { kCipherNone = 0, kCipherTkip = 3, kCipherAesCcm = 5, kCipherAesGcm = 11, kCipherAesGcm256 = 12 };
struct WifiSecurity { uint32_t auth, cipher; };
inline int securityCipherRank(uint32_t cipher) {
  switch (cipher) { case kCipherAesGcm256: return 4; case kCipherAesGcm: return 3; case kCipherAesCcm: return 2; case kCipherTkip: return 1; default: return 0; }
}
inline uint32_t securitySuiteCipher(const uint8_t *suite, bool wpa) {
  if (wpa) { if (suite[0] != 0x00 || suite[1] != 0x50 || suite[2] != 0xf2) return 0; }
  else if (suite[0] != 0x00 || suite[1] != 0x0f || suite[2] != 0xac) return 0;
  switch (suite[3]) {
    case 2: return kCipherTkip;
    case 4: return kCipherAesCcm;
    case 8: return kCipherAesGcm;
    case 9: return kCipherAesGcm256;
    default: return 0;
  }
}
inline bool securityParseRsn(const uint8_t *body, unsigned length, bool wpa, WifiSecurity &out) {
  if (length < 2) return false;
  unsigned at = 2;   // version
  if (length < at + 4 + 2) return false;
  at += 4;           // group cipher suite
  const unsigned pairwise = body[at] | (unsigned(body[at + 1]) << 8);
  at += 2;
  if (pairwise > (length - at) / 4) return false;
  uint32_t cipher = 0;
  for (unsigned i = 0; i < pairwise; i++, at += 4) {
    const uint32_t candidate = securitySuiteCipher(body + at, wpa);
    if (securityCipherRank(candidate) > securityCipherRank(cipher)) cipher = candidate;
  }
  if (length < at + 2) return false;
  const unsigned akm = body[at] | (unsigned(body[at + 1]) << 8);
  at += 2;
  if (akm > (length - at) / 4) return false;
  bool psk = false, sae = false, sha256 = false;
  for (unsigned i = 0; i < akm; i++, at += 4) {
    const uint8_t *suite = body + at;
    const bool oui = wpa ? (suite[0] == 0x00 && suite[1] == 0x50 && suite[2] == 0xf2)
                         : (suite[0] == 0x00 && suite[1] == 0x0f && suite[2] == 0xac);
    if (!oui) continue;
    switch (suite[3]) {
      case 2: case 4: psk = true; break;
      case 6: sha256 = true; break;
      case 8: case 9: case 24: case 25: sae = true; break;
      default: break;
    }
  }
  uint32_t auth;
  if (wpa) auth = kAuthWpaPsk;
  else if (psk) auth = kAuthWpa2Psk;
  else if (sae) auth = kAuthWpa3Sae;
  else if (sha256) auth = kAuthSha256Psk;
  else auth = kAuthWpa2Psk;
  if (!cipher) cipher = wpa ? kCipherTkip : kCipherAesCcm;
  out.auth = auth; out.cipher = cipher;
  return true;
}
// RSN (id 48) wins over WPA (id 221, 00-50-f2:1). A transition AP (PSK + SAE) reports WPA2-PSK.
inline WifiSecurity parseSecurity(const uint8_t *ies, unsigned length) {
  bool haveRsn = false, haveWpa = false;
  WifiSecurity rsn{kAuthNone, kCipherNone}, wpa{kAuthNone, kCipherNone};
  for (unsigned i = 0; i + 2 <= length;) {
    const unsigned id = ies[i], size = ies[i + 1];
    if (i + 2 + size > length) break;
    const uint8_t *body = ies + i + 2;
    if (id == 48 && !haveRsn) haveRsn = securityParseRsn(body, size, false, rsn);
    else if (id == 221 && !haveWpa && size >= 4 && body[0] == 0x00 && body[1] == 0x50 && body[2] == 0xf2 && body[3] == 1)
      haveWpa = securityParseRsn(body + 4, size - 4, true, wpa);
    i += 2 + size;
  }
  if (haveRsn) return rsn;
  if (haveWpa) return wpa;
  return {kAuthNone, kCipherNone};
}
// Uppercase a two-letter ISO 3166 alpha2 (or world "00"); a trailing NUL is optional.
inline bool normalizeCountry(const char *input, unsigned length, char output[3]) {
  if (!input || length < 2) return false;
  char a = input[0], b = input[1];
  if (a >= 'a' && a <= 'z') a = char(a - 'a' + 'A');
  if (b >= 'a' && b <= 'z') b = char(b - 'a' + 'A');
  if (!((a >= 'A' && a <= 'Z' && b >= 'A' && b <= 'Z') || (a == '0' && b == '0'))) return false;
  output[0] = a; output[1] = b; output[2] = 0;
  return true;
}
}  // namespace marble_wifi
#endif
