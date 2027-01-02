// SPDX-License-Identifier: BSD-2-Clause-Patent
/* Injectable RootHide tweak probe (slice3 H.1).
 *
 * Constructor writes pid, process name, dyld image count and image names to:
 *   $MARBLE_PROBE_LOG, else <__MARBLE_JBROOT>/var/mobile/Library/RootHide/probe.log
 *   when __MARBLE_JBROOT is present, else /private/var/mobile/Library/RootHide/probe.log
 * (parent directories are not created).
 * Marker gating: $MARBLE_PROBE_MARKER when set, else
 * <__MARBLE_JBROOT>/.marble-roothide when __MARBLE_JBROOT is present; logging
 * only happens if that path is an existing regular file.
 * $MARBLE_PROBE_DISABLED=1 suppresses logging.
 */
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define DEFAULT_PROBE_LOG "/private/var/mobile/Library/RootHide/probe.log"

static bool probe_marker_allows(bool *marker_gated)
{
    *marker_gated = false;
    const char *disabled = getenv("MARBLE_PROBE_DISABLED");
    if (disabled && disabled[0] && strcmp(disabled, "0") != 0)
        return false;
    const char *marker = getenv("MARBLE_PROBE_MARKER");
    char derived[PATH_MAX];
    if (!marker || !marker[0]) {
        const char *jbroot = getenv("__MARBLE_JBROOT");
        if (!jbroot || !jbroot[0])
            return true;
        int n = snprintf(derived, sizeof(derived), "%s/.marble-roothide", jbroot);
        if (n <= 0 || (size_t)n >= sizeof(derived))
            return false;
        marker = derived;
    }
    *marker_gated = true;
    struct stat st;
    return stat(marker, &st) == 0 && S_ISREG(st.st_mode);
}

static const char *probe_log_path(char *derived, size_t cap)
{
    const char *path = getenv("MARBLE_PROBE_LOG");
    if (path && path[0])
        return path;
    const char *jbroot = getenv("__MARBLE_JBROOT");
    if (jbroot && jbroot[0]) {
        int n = snprintf(derived, cap, "%s/var/mobile/Library/RootHide/probe.log", jbroot);
        if (n > 0 && (size_t)n < cap)
            return derived;
    }
    return DEFAULT_PROBE_LOG;
}

static void probe_write_all(int fd, const char *buf, size_t len)
{
    size_t done = 0;
    while (done < len) {
        ssize_t n = write(fd, buf + done, len - done);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            break;
        }
        if (n == 0)
            break;
        done += (size_t)n;
    }
}

__attribute__((constructor))
static void marble_roothide_tweak_probe_init(void)
{
    bool marker_gated = false;
    if (!probe_marker_allows(&marker_gated))
        return;
    char derived[PATH_MAX];
    const char *path = probe_log_path(derived, sizeof(derived));
    int fd = open(path, O_WRONLY | O_CREAT | O_APPEND, 0600);
    if (fd < 0)
        return;
    char line[512];
    const char *prog = getprogname();
    if (!prog)
        prog = "?";
    uint32_t images = _dyld_image_count();
    int n = snprintf(line, sizeof(line), "pid=%d prog=%s images=%u marker=%d\n",
                     (int)getpid(), prog, images, marker_gated ? 1 : 0);
    if (n > 0)
        probe_write_all(fd, line, (size_t)n < sizeof(line) ? (size_t)n : sizeof(line) - 1);
    for (uint32_t i = 0; i < images; i++) {
        const char *name = _dyld_get_image_name(i);
        if (!name)
            continue;
        n = snprintf(line, sizeof(line), "image[%u]=%s\n", i, name);
        if (n > 0)
            probe_write_all(fd, line, (size_t)n < sizeof(line) ? (size_t)n : sizeof(line) - 1);
    }
    close(fd);
}
