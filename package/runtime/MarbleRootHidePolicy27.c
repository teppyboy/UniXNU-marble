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
#include <stddef.h>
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

#ifdef MARBLE_ROOTHIDE_HOST_TEST
static int rh_host_enabled = 0;

void marble_roothide_host_set_enabled(int enabled)
{
    rh_host_enabled = enabled ? 1 : 0;
}
#endif

/* Boot-arg gate: marble-roothide=1 enables hiding; anything else keeps the
 * stock view. Cached after the first query (boot args are immutable). */
boolean_t native_marble_roothide_enabled(void)
{
#ifdef MARBLE_ROOTHIDE_HOST_TEST
    return rh_host_enabled ? TRUE : FALSE;
#else
    static int enabled = -1;
    if (enabled < 0) {
        uint32_t value = 0;
        enabled = (PE_parse_boot_argn("marble-roothide", &value, sizeof(value)) &&
                   value == 1) ? 1 : 0;
    }
    return enabled == 1 ? TRUE : FALSE;
#endif
}

/* A process sees the real RootHide view when it is root (setup/helpers) or
 * was marked as injected/allowlisted at exec. Uninjected non-root processes
 * are hidden from jbroot state. */
boolean_t native_marble_roothide_process_marked(boolean_t injected, boolean_t root)
{
    return (injected || root) ? TRUE : FALSE;
}

static bool rh_match_prefix(const char *path, const char *prefix)
{
    size_t len = strlen(prefix);
    return strncmp(path, prefix, len) == 0 && (path[len] == '\0' || path[len] == '/');
}

static bool rh_path_has_traversal(const char *path)
{
    for (const char *p = path; *p; ++p) {
        if (p[0] != '/' || p[1] != '.')
            continue;
        if (p[2] == '.' && (p[3] == '/' || p[3] == '\0'))
            return true;
        if (p[2] == '/' || p[2] == '\0')
            return true;
    }
    return false;
}

static const char *rh_canonical_path(const char *path)
{
    if (strncmp(path, "/private/var/", 13) == 0)
        return path + 8;
    if (strncmp(path, "/private/tmp/", 13) == 0)
        return path + 8;
    return path;
}

/* Directory-entry hiding for readdir / getattrlistbulk when caller is unmarked. */
boolean_t native_marble_roothide_hidden_name(const char *name, size_t len, boolean_t marked)
{
    if (marked || !name || len == 0)
        return FALSE;
    if (len >= MARBLE_JBROOT_PREFIX_LEN &&
        memcmp(name, MARBLE_JBROOT_PREFIX, MARBLE_JBROOT_PREFIX_LEN) == 0)
        return TRUE;
    if ((len == 7 && memcmp(name, ".jbroot", 7) == 0) ||
        (len == 6 && memcmp(name, "jbroot", 6) == 0) ||
        (len == 16 && memcmp(name, ".marble-roothide", 16) == 0))
        return TRUE;
    return FALSE;
}

/* Scoped directory-entry hiding: parent directory path decides whether the
 * generic "marble" / "jbroot" names are hidden in addition to .jbroot-*. */
boolean_t native_marble_roothide_hidden_entry(const char *dirpath, const char *name,
                                              size_t len, boolean_t marked)
{
    if (marked || !name || len == 0)
        return FALSE;
    if (native_marble_roothide_hidden_name(name, len, marked))
        return TRUE;
    if (!dirpath)
        return FALSE;
    const char *canonical = rh_canonical_path(dirpath);
    bool sensitive = rh_match_prefix(canonical, "/var/containers/Bundle/Application") ||
                     rh_match_prefix(canonical, "/var/mobile/Containers/Shared/AppGroup") ||
                     rh_match_prefix(canonical, "/var/db") ||
                     rh_match_prefix(canonical, "/var/ngpu") ||
                     rh_match_prefix(canonical, "/tmp") ||
                     rh_match_prefix(canonical, "/var/mobile/Library/RootHide");
    if (!sensitive)
        return FALSE;
    if ((len == 6 && memcmp(name, "marble", 6) == 0) ||
        (len == 6 && memcmp(name, "jbroot", 6) == 0))
        return TRUE;
    return FALSE;
}

/* Full-path hiding for lookup/open/stat/access/getattr when caller is unmarked. */
boolean_t native_marble_roothide_hidden_path(const char *path, boolean_t marked)
{
    if (marked || !path || path[0] != '/')
        return FALSE;
    if (rh_path_has_traversal(path))
        return TRUE;
    const char *canonical = rh_canonical_path(path);
    if (rh_match_prefix(canonical, "/var/jb") ||
        rh_match_prefix(canonical, "/var/db/marble") ||
        rh_match_prefix(canonical, "/var/ngpu/jbroot") ||
        rh_match_prefix(canonical, "/var/mobile/Library/RootHide") ||
        rh_match_prefix(canonical, "/tmp/bin") ||
        rh_match_prefix(canonical, "/tmp/usr/bin") ||
        rh_match_prefix(canonical, "/Applications/Sileo.app") ||
        rh_match_prefix(canonical, "/.jbroot") ||
        strncmp(canonical, "/.jbroot-", 9) == 0)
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

/* Process path queries (proc_pidpath, vnode path info) use the same rules. */
boolean_t native_marble_roothide_hidden_proc_path(const char *path, boolean_t marked)
{
    return native_marble_roothide_hidden_path(path, marked);
}

static bool rh_jbroot_info(const char *path, const char **inner, bool *appgroup)
{
    if (!path || path[0] != '/' || rh_path_has_traversal(path))
        return false;
    const char *canonical = rh_canonical_path(path);
    const char *rest = NULL;
    bool ag = false;
    if (strncmp(canonical, "/var/containers/Bundle/Application/", 35) == 0)
        rest = canonical + 35;
    else if (strncmp(canonical, "/var/mobile/Containers/Shared/AppGroup/", 39) == 0) {
        rest = canonical + 39;
        ag = true;
    } else
        return false;
    if (!marble_roothide_valid_name(rest, NULL))
        return false;
    if (rest[MARBLE_JBROOT_NAME_LEN] != '\0' && rest[MARBLE_JBROOT_NAME_LEN] != '/')
        return false;
    if (inner)
        *inner = rest + MARBLE_JBROOT_NAME_LEN;
    if (appgroup)
        *appgroup = ag;
    return true;
}

static bool rh_path_under_jbroot(const char *path)
{
    return rh_jbroot_info(path, NULL, NULL);
}

/* Exec-time allowlist: RootHide code under a valid jbroot plus the known
 * injected UI/daemon binaries under system locations keep the real view.
 * Bare basenames from user app containers must never match. */
boolean_t native_marble_roothide_exec_allowlisted(const char *path, const char *progname)
{
    if (rh_path_under_jbroot(path))
        return TRUE;
    if (!path || path[0] != '/' || rh_path_has_traversal(path) ||
        !progname || !progname[0])
        return FALSE;
    static const char *const kSystemRoots[] = {
        "/System/", "/usr/", "/bin/", "/sbin/", "/Applications/",
        "/private/var/staged_system_apps/",
    };
    bool system_path = false;
    for (size_t i = 0; i < sizeof(kSystemRoots) / sizeof(kSystemRoots[0]); ++i) {
        if (strncmp(path, kSystemRoots[i], strlen(kSystemRoots[i])) == 0) {
            system_path = true;
            break;
        }
    }
    if (!system_path)
        return FALSE;
    static const char *const kAllowed[] = {
        "SpringBoard", "lsd", "backboardd", "PosterBoard", "Photos",
        "Preferences", "Spotlight", "InputUI", "MobileSlideShow",
        "driverkitd", "audiomxd", "powerexperienced", "installd",
        "MobileInstallationHelperService", "marble-jbroot-setup",
        "marble-fixlinks",
    };
    for (size_t i = 0; i < sizeof(kAllowed) / sizeof(kAllowed[0]); ++i) {
        if (strcmp(progname, kAllowed[i]) == 0)
            return TRUE;
    }
    return FALSE;
}

/* A valid randomized jbroot component embedded in a bounded value. */
static bool rh_value_has_valid_jbroot(const char *value, size_t len)
{
    for (size_t i = 0; i + MARBLE_JBROOT_NAME_LEN <= len; ++i) {
        if (memcmp(value + i, MARBLE_JBROOT_PREFIX, MARBLE_JBROOT_PREFIX_LEN) != 0)
            continue;
        char name[MARBLE_JBROOT_NAME_LEN + 1];
        memcpy(name, value + i, MARBLE_JBROOT_NAME_LEN);
        name[MARBLE_JBROOT_NAME_LEN] = '\0';
        if (marble_roothide_valid_name(name, NULL))
            return true;
    }
    return false;
}

/* Exec environment marker: RootHide injects __MARBLE_JBROOT or a RootHide
 * dylib path inside a valid jbroot into allowlisted processes; their children
 * keep visibility. Requiring the randomized valid jbroot component prevents a
 * user-supplied env value from self-marking an uninjected process. */
boolean_t native_marble_roothide_env_injected(const char *env, size_t len)
{
    if (!env || len == 0)
        return FALSE;
    size_t pos = 0;
    while (pos < len) {
        const char *entry = env + pos;
        size_t remain = len - pos;
        const char *nul = memchr(entry, '\0', remain);
        size_t elen = nul ? (size_t)(nul - entry) : remain;
        if (elen >= 16 && memcmp(entry, "__MARBLE_JBROOT=", 16) == 0) {
            if (rh_value_has_valid_jbroot(entry + 16, elen - 16))
                return TRUE;
        }
        static const char dyld_prefix[] = "DYLD_INSERT_LIBRARIES=";
        if (elen > sizeof(dyld_prefix) - 1 &&
            memcmp(entry, dyld_prefix, sizeof(dyld_prefix) - 1) == 0) {
            const char *val = entry + sizeof(dyld_prefix) - 1;
            size_t vlen = elen - (sizeof(dyld_prefix) - 1);
            if (rh_value_has_valid_jbroot(val, vlen))
                return TRUE;
        }
        if (!nul)
            break;
        pos += elen + 1;
    }
    return FALSE;
}

/* Filter RootHide/board policy tokens from kern.bootargs for unmarked
 * non-root callers. Returns the written length. */
size_t native_marble_roothide_filter_bootargs(const char *in, char *out, size_t cap)
{
    if (!out || cap == 0)
        return 0;
    if (!in) {
        out[0] = '\0';
        return 0;
    }
    size_t w = 0;
    const char *p = in;
    while (*p) {
        while (*p == ' ' || *p == '\t')
            ++p;
        if (!*p)
            break;
        const char *start = p;
        while (*p && *p != ' ' && *p != '\t')
            ++p;
        size_t len = (size_t)(p - start);
        bool hide = (len >= 7 && memcmp(start, "appsync", 7) == 0 &&
                     (len == 7 || start[7] == '=')) ||
                    (len >= 7 && memcmp(start, "marble-", 7) == 0);
        if (hide)
            continue;
        if (w && w + 1 < cap)
            out[w++] = ' ';
        if (w >= cap || len >= cap - w) {
            if (w > 0 && out[w - 1] == ' ')
                --w;
            break;
        }
        memcpy(out + w, start, len);
        w += len;
    }
    out[w] = '\0';
    return w;
}

/* Hard-deny list: never inject RootHide dylibs into critical system or SSH daemons. */
boolean_t native_marble_roothide_inject_denied(const char *progname)
{
    static const char *const kDenied[] = {
        "launchd", "amfid", "trustd", "securityd", "configd", "notifyd",
        "logd", "opendirectoryd", "keybagd", "watchdogd", "usermanagerd",
        "GSSCred", "lskdd", "fairplaydeviceidentityd", "adid", "absd",
        "dropbear", "marble-dropbear", "sshd", "irisind", "irisin-install",
        "marble-ssh-shell", "marble-ssh-dash", "sftp-server",
        "irisin-cli", "AudioConverterService", "marble-jbroot-setup",
    };
    if (!progname || !progname[0])
        return TRUE;
    for (size_t i = 0; i < sizeof(kDenied) / sizeof(kDenied[0]); ++i) {
        if (strcmp(progname, kDenied[i]) == 0)
            return TRUE;
    }
    return FALSE;
}

/* Targeted RootHide tweak-injection predicate. True only for enabled boots,
 * non-denied targets, traversal-free paths, and either a bounded daemon
 * basename under a system root or a main executable of a user .app bundle
 * under Bundle/Application. Marker/dylib existence is checked by the caller. */
boolean_t native_marble_roothide_should_inject(const char *path, const char *progname)
{
    if (!native_marble_roothide_enabled())
        return FALSE;
    if (!path || path[0] != '/' || !progname || !progname[0])
        return FALSE;
    if (rh_path_has_traversal(path))
        return FALSE;
    if (native_marble_roothide_inject_denied(progname))
        return FALSE;
    const char *base = strrchr(path, '/');
    base = base ? base + 1 : path;
    if (!base[0] || strcmp(base, progname) != 0)
        return FALSE;

    static const char *const kSystemRoots[] = {
        "/System/", "/usr/", "/bin/", "/sbin/", "/Applications/",
        "/private/var/staged_system_apps/", "/var/staged_system_apps/",
    };
    bool system_path = false;
    for (size_t i = 0; i < sizeof(kSystemRoots) / sizeof(kSystemRoots[0]); ++i) {
        if (strncmp(path, kSystemRoots[i], strlen(kSystemRoots[i])) == 0) {
            system_path = true;
            break;
        }
    }
    if (system_path) {
        static const char *const kAllowed[] = {
            "SpringBoard", "lsd", "cfprefsd", "backboardd", "Preferences",
            "PosterBoard", "Photos", "Spotlight", "InputUI", "MobileSlideShow",
        };
        for (size_t i = 0; i < sizeof(kAllowed) / sizeof(kAllowed[0]); ++i) {
            if (strcmp(progname, kAllowed[i]) == 0)
                return TRUE;
        }
    }

    const char *canonical = rh_canonical_path(path);
    const char *rest = NULL;
    if (strncmp(canonical, "/var/containers/Bundle/Application/", 35) == 0)
        rest = canonical + 35;
    if (rest && rest[0]) {
        const char *scan = rest;
        while ((scan = strstr(scan, ".app/")) != NULL) {
            const char *exe = scan + 5;
            if (exe[0] && !strchr(exe, '/'))
                return TRUE;
            scan = exe;
        }
    }
    return FALSE;
}

/* Validate that jbroot is exactly a randomized container under
 * Bundle/Application or AppGroup so <jbroot>/.marble-roothide is well formed. */
boolean_t native_marble_roothide_marker_path_valid(const char *jbroot)
{
    if (!jbroot || !jbroot[0])
        return FALSE;
    const char *inner = NULL;
    if (!rh_jbroot_info(jbroot, &inner, NULL))
        return FALSE;
    return (inner && inner[0] == '\0') ? TRUE : FALSE;
}

/* Marked-injected process sandbox bypass for RootHide paths: read/exec under
 * any valid jbroot; write only under the secondary AppGroup container's var
 * subtree. Traversal is rejected by rh_jbroot_info. */
boolean_t native_marble_roothide_allow_path(const char *path, boolean_t write_ok)
{
    if (!native_marble_roothide_enabled())
        return FALSE;
    const char *inner = NULL;
    bool appgroup = false;
    if (!rh_jbroot_info(path, &inner, &appgroup))
        return FALSE;
    if (!write_ok)
        return TRUE;
    if (!appgroup || !inner || inner[0] != '/')
        return FALSE;
    return (strncmp(inner, "/var", 4) == 0 &&
            (inner[4] == '\0' || inner[4] == '/')) ? TRUE : FALSE;
}

/* Parse /private/var/db/marble/jbrand: exactly 16 uppercase hex digits plus
 * optional trailing whitespace; XOR checksum of bytes 1..7 must equal byte 0. */
bool marble_roothide_parse_jbrand(const char *text, size_t len, uint64_t *out_brand)
{
    if (!text || len < 16u)
        return false;
    uint64_t val = 0;
    for (unsigned i = 0; i < 16u; ++i) {
        uint8_t nib = 0;
        if (!rh_hex_nibble(text[i], &nib))
            return false;
        val = (val << 4) | nib;
    }
    if (val == 0)
        return false;
    for (size_t i = 16u; i < len; ++i) {
        char c = text[i];
        if (c != ' ' && c != '\t' && c != '\r' && c != '\n')
            return false;
    }
    uint8_t csum = (uint8_t)(((val >> 8) ^ (val >> 16) ^ (val >> 24) ^
                              (val >> 32) ^ (val >> 40) ^ (val >> 48) ^
                              (val >> 56)) & 0xffu);
    if ((uint8_t)(val & 0xffu) != csum)
        return false;
    if (out_brand)
        *out_brand = val;
    return true;
}

/* Format a brand as .jbroot-<16 uppercase hex>; returns the name length or 0
 * when the buffer cannot hold the name and terminator. */
size_t marble_roothide_format_jbroot(uint64_t brand, char *out, size_t cap)
{
    if (!out || cap < MARBLE_JBROOT_NAME_LEN + 1)
        return 0;
    static const char kHex[] = "0123456789ABCDEF";
    memcpy(out, MARBLE_JBROOT_PREFIX, MARBLE_JBROOT_PREFIX_LEN);
    for (unsigned i = 0; i < 16u; ++i) {
        unsigned shift = (15u - i) * 4u;
        out[MARBLE_JBROOT_PREFIX_LEN + i] = kHex[(brand >> shift) & 0xfu];
    }
    out[MARBLE_JBROOT_NAME_LEN] = '\0';
    return MARBLE_JBROOT_NAME_LEN;
}
