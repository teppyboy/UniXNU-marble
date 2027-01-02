// SPDX-License-Identifier: BSD-2-Clause-Patent
/* Freestanding RootHide jbroot validation and detection-hiding policy for
 * XNU 12377.121.6. All checks are gated on boot arg marble-roothide=1 (default
 * 0) and fail closed on malformed names, traversal, or uninjected callers. */
#ifndef MARBLE_ROOTHIDE_HOST_TEST
#include <sys/param.h>
#include <sys/systm.h>
#include <pexpert/pexpert.h>
#else
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
typedef int boolean_t;
#define TRUE 1
#define FALSE 0
#endif

#define MARBLE_JBROOT_PREFIX     ".jbroot-"
#define MARBLE_JBROOT_PREFIX_LEN 8u
#define MARBLE_JBROOT_NAME_LEN   24u

static bool rh_hex_nibble(char c, uint8_t *out)
{
    if (c >= '0' && c <= '9') {
        *out = (uint8_t)(c - '0');
        return true;
    }
    if (c >= 'A' && c <= 'F') {
        *out = (uint8_t)(c - 'A' + 10);
        return true;
    }
    return false;
}

bool marble_roothide_valid_name(const char *name, uint64_t *out_brand)
{
    if (!name || strncmp(name, MARBLE_JBROOT_PREFIX, MARBLE_JBROOT_PREFIX_LEN) != 0)
        return false;
    uint64_t val = 0;
    for (unsigned i = 0; i < 16u; ++i) {
        uint8_t nib = 0;
        if (!rh_hex_nibble(name[MARBLE_JBROOT_PREFIX_LEN + i], &nib))
            return false;
        val = (val << 4) | nib;
    }
    if (val == 0 || (name[MARBLE_JBROOT_NAME_LEN] != '\0' && name[MARBLE_JBROOT_NAME_LEN] != '/'))
        return false;
    uint8_t csum = (uint8_t)(((val >> 8) ^ (val >> 16) ^ (val >> 24) ^
                              (val >> 32) ^ (val >> 40) ^ (val >> 48) ^
                              (val >> 56)) & 0xffu);
    if ((uint8_t)(val & 0xffu) != csum)
        return false;
    if (out_brand)
        *out_brand = val;
    return true;
}

static bool rh_match_prefix(const char *path, const char *prefix)
{
    size_t len = strlen(prefix);
    return strncmp(path, prefix, len) == 0 && (path[len] == '\0' || path[len] == '/');
}

/* Directory-entry hiding for readdir / getattrlistbulk when caller is unmarked. */
boolean_t native_marble_roothide_hidden_name(const char *name, size_t len, boolean_t marked)
{
    if (marked || !name || len == 0)
        return FALSE;
    if (len >= MARBLE_JBROOT_PREFIX_LEN &&
        memcmp(name, MARBLE_JBROOT_PREFIX, MARBLE_JBROOT_PREFIX_LEN) == 0)
        return TRUE;
    if ((len == 6 && memcmp(name, "jbroot", 6) == 0) ||
        (len == 16 && memcmp(name, ".marble-roothide", 16) == 0))
        return TRUE;
    return FALSE;
}

/* Full-path hiding for lookup/open/stat/access/getattr when caller is unmarked. */
boolean_t native_marble_roothide_hidden_path(const char *path, boolean_t marked)
{
    if (marked || !path || path[0] != '/')
        return FALSE;
    const char *canonical = strncmp(path, "/private/var/", 13) == 0 ? path + 8 : path;
    if (rh_match_prefix(canonical, "/var/jb") ||
        rh_match_prefix(canonical, "/var/db/marble") ||
        rh_match_prefix(canonical, "/var/ngpu/jbroot") ||
        rh_match_prefix(canonical, "/var/mobile/Library/RootHide"))
        return TRUE;
    const char *rest = NULL;
    if (strncmp(canonical, "/var/containers/Bundle/Application/", 35) == 0)
        rest = canonical + 35;
    else if (strncmp(canonical, "/var/mobile/Containers/Shared/AppGroup/", 39) == 0)
        rest = canonical + 39;
    if (rest && strncmp(rest, MARBLE_JBROOT_PREFIX, MARBLE_JBROOT_PREFIX_LEN) == 0)
        return TRUE;
    return FALSE;
}

/* Hard-deny list: never inject RootHide dylibs into critical system or SSH daemons. */
boolean_t native_marble_roothide_inject_denied(const char *progname)
{
    static const char *const kDenied[] = {
        "launchd", "amfid", "trustd", "securityd", "configd", "notifyd",
        "logd", "opendirectoryd", "keybagd", "watchdogd", "usermanagerd",
        "GSSCred", "lskdd", "fairplaydeviceidentityd", "adid", "absd",
        "dropbear", "marble-dropbear", "sshd", "irisind", "irisin-install",
        "marble-jbroot-setup",
    };
    if (!progname || !progname[0])
        return TRUE;
    for (size_t i = 0; i < sizeof(kDenied) / sizeof(kDenied[0]); ++i) {
        if (strcmp(progname, kDenied[i]) == 0)
            return TRUE;
    }
    return FALSE;
}
