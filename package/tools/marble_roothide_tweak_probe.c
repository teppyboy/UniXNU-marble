// SPDX-License-Identifier: BSD-2-Clause-Patent
/* Injectable RootHide tweak probe (slice3 H.1).
 *
 * Constructor writes pid, process name, dyld image count and image names to:
 *   $MARBLE_PROBE_LOG (default /private/var/mobile/Library/RootHide/probe.log)
 * Marker gating: when $MARBLE_PROBE_MARKER is set, logging only happens if that
 * path is an existing regular file (mirrors <jbroot>/.marble-roothide).
 * $MARBLE_PROBE_DISABLED=1 suppresses logging.
 */
#include <errno.h>
#include <fcntl.h>
#include <mach-o/dyld.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define DEFAULT_PROBE_LOG "/private/var/mobile/Library/RootHide/probe.log"

static bool probe_marker_allows(void)
{
    const char *disabled = getenv("MARBLE_PROBE_DISABLED");
    if (disabled && disabled[0] && strcmp(disabled, "0") != 0)
        return false;
    const char *marker = getenv("MARBLE_PROBE_MARKER");
    if (!marker || !marker[0])
        return true;
    struct stat st;
    return stat(marker, &st) == 0 && S_ISREG(st.st_mode);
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
    if (!probe_marker_allows())
        return;
    const char *path = getenv("MARBLE_PROBE_LOG");
    if (!path || !path[0])
        path = DEFAULT_PROBE_LOG;
    int fd = open(path, O_WRONLY | O_CREAT | O_APPEND, 0600);
    if (fd < 0)
        return;
    char line[512];
    const char *prog = getprogname();
    if (!prog)
        prog = "?";
    uint32_t images = _dyld_image_count();
    int n = snprintf(line, sizeof(line), "pid=%d prog=%s images=%u\n",
                     (int)getpid(), prog, images);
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
