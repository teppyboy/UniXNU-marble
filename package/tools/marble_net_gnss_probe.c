// SPDX-License-Identifier: BSD-2-Clause-Patent
/* Read-only cellular/baseband + GNSS readiness probe.
 *
 * Reports one machine-readable line per check:
 *   NET_GNSS_PROBE <name> <PASS|FAIL|SKIP> <detail>
 * and a final summary:
 *   NET_GNSS_PROBE_SUMMARY pass=N fail=N skip=N
 * Exits 0 iff fail==0. No files are written, no services are started.
 *
 * Optional: --verbose adds NET_GNSS_PROBE_DETAIL lines.
 */
#define _DARWIN_C_SOURCE
#include <TargetConditionals.h>
#include <arpa/inet.h>
#include <dirent.h>
#include <errno.h>
#include <ifaddrs.h>
#include <inttypes.h>
#include <net/if.h>
#include <net/if_dl.h>
#include <net/if_var.h>
#if defined(__has_include)
#if __has_include(<net/route.h>)
#include <net/route.h>
#endif
#endif
#ifndef RTM_IFINFO2
#define RTM_IFINFO2 0x12
#endif
#include <netinet/in.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <sys/types.h>
#include <unistd.h>

#define MAX_IFACES 32

struct IfEntry {
    char name[IFNAMSIZ];
    bool required;
    bool seen;
    unsigned flags;
    bool has_v4, has_v6;
    char v4[INET_ADDRSTRLEN];
    char v6[INET6_ADDRSTRLEN];
    bool has_stats;
    uint64_t rx_pkts, tx_pkts, rx_bytes, tx_bytes;
    uint32_t rx_err, tx_err, rx_drops;
    uint32_t mtu;
};

static int g_pass, g_fail, g_skip;
static bool g_verbose;

static void report(const char *name, int state, const char *detail)
{
    const char *word = state > 0 ? "PASS" : (state < 0 ? "FAIL" : "SKIP");
    printf("NET_GNSS_PROBE %s %s %s\n", name, word, detail ? detail : "");
    if (state > 0)
        g_pass++;
    else if (state < 0)
        g_fail++;
    else
        g_skip++;
}

static struct IfEntry *find_entry(struct IfEntry *list, size_t count, const char *name)
{
    for (size_t i = 0; i < count; i++)
        if (strcmp(list[i].name, name) == 0)
            return &list[i];
    return NULL;
}

static bool is_interesting_iface(const char *name)
{
    if (strcmp(name, "en0") == 0 || strcmp(name, "pdp_ip0") == 0)
        return true;
    return strncmp(name, "pdp_ip", 6) == 0 && name[6] != '\0';
}

static struct IfEntry *add_iface(struct IfEntry *list, size_t *count, const char *name,
                                 bool required)
{
    struct IfEntry *e = find_entry(list, *count, name);
    if (e) {
        if (required)
            e->required = true;
        return e;
    }
    if (*count >= MAX_IFACES)
        return NULL;
    e = &list[(*count)++];
    memset(e, 0, sizeof(*e));
    snprintf(e->name, sizeof(e->name), "%s", name);
    e->required = required;
    return e;
}

static void collect_addresses(struct IfEntry *list, size_t *count)
{
    struct ifaddrs *items = NULL;
    if (getifaddrs(&items) != 0) {
        if (g_verbose)
            printf("NET_GNSS_PROBE_DETAIL getifaddrs error=%d\n", errno);
        return;
    }
    for (struct ifaddrs *i = items; i; i = i->ifa_next) {
        if (!i->ifa_name || !is_interesting_iface(i->ifa_name))
            continue;
        struct IfEntry *e = add_iface(list, count, i->ifa_name, false);
        if (!e)
            continue;
        e->seen = true;
        e->flags |= i->ifa_flags;
        if (!i->ifa_addr)
            continue;
        if (i->ifa_addr->sa_family == AF_INET && !e->has_v4) {
            const struct sockaddr_in *a = (const struct sockaddr_in *)i->ifa_addr;
            if (inet_ntop(AF_INET, &a->sin_addr, e->v4, sizeof(e->v4)))
                e->has_v4 = true;
        } else if (i->ifa_addr->sa_family == AF_INET6 && !e->has_v6) {
            const struct sockaddr_in6 *a = (const struct sockaddr_in6 *)i->ifa_addr;
            if (inet_ntop(AF_INET6, &a->sin6_addr, e->v6, sizeof(e->v6)))
                e->has_v6 = true;
        } else if (i->ifa_addr->sa_family == AF_LINK && i->ifa_data && !e->has_stats) {
            const struct if_data *d = (const struct if_data *)i->ifa_data;
            e->has_stats = true;
            e->rx_pkts = d->ifi_ipackets;
            e->tx_pkts = d->ifi_opackets;
            e->rx_bytes = d->ifi_ibytes;
            e->tx_bytes = d->ifi_obytes;
            e->rx_err = d->ifi_ierrors;
            e->tx_err = d->ifi_oerrors;
            e->rx_drops = d->ifi_iqdrops;
            e->mtu = d->ifi_mtu;
        }
    }
    freeifaddrs(items);
}

/* Prefer the 64-bit counters from the routing sysctl. */
static void collect_stats64(struct IfEntry *list, size_t *count)
{
    int mib[6] = { CTL_NET, PF_ROUTE, 0, 0, NET_RT_IFLIST2, 0 };
    size_t len = 0;
    if (sysctl(mib, 6, NULL, &len, NULL, 0) != 0 || len == 0)
        return;
    char *buf = malloc(len);
    if (!buf)
        return;
    if (sysctl(mib, 6, buf, &len, NULL, 0) != 0) {
        free(buf);
        return;
    }
    for (char *p = buf; p + (int)sizeof(struct if_msghdr) <= buf + len; ) {
        struct if_msghdr *ifm = (struct if_msghdr *)p;
        if (ifm->ifm_msglen == 0)
            break;
        if (ifm->ifm_type == RTM_IFINFO2 &&
            ifm->ifm_msglen >= (int)sizeof(struct if_msghdr2)) {
            struct if_msghdr2 *if2 = (struct if_msghdr2 *)ifm;
            char name[IFNAMSIZ] = {0};
            if (if_indextoname(if2->ifm_index, name)) {
                struct IfEntry *e = find_entry(list, *count, name);
                if (e) {
                    const struct if_data64 *d = &if2->ifm_data;
                    e->seen = true;
                    e->flags |= (unsigned)if2->ifm_flags;
                    e->has_stats = true;
                    e->rx_pkts = d->ifi_ipackets;
                    e->tx_pkts = d->ifi_opackets;
                    e->rx_bytes = d->ifi_ibytes;
                    e->tx_bytes = d->ifi_obytes;
                    e->rx_err = d->ifi_ierrors;
                    e->tx_err = d->ifi_oerrors;
                    e->rx_drops = d->ifi_iqdrops;
                    e->mtu = d->ifi_mtu;
                }
            }
        }
        p += ifm->ifm_msglen;
    }
    free(buf);
}

static void report_interface(const struct IfEntry *e)
{
    char detail[512];
    char addrs[192] = "none";
    if (e->has_v4 || e->has_v6) {
        snprintf(addrs, sizeof(addrs), "v4=%s v6=%s",
                 e->has_v4 ? e->v4 : "-", e->has_v6 ? e->v6 : "-");
    }
    snprintf(detail, sizeof(detail),
             "flags=0x%x%s%s mtu=%u addr[%s] rx_pkts=%" PRIu64 " tx_pkts=%" PRIu64
             " rx_bytes=%" PRIu64 " tx_bytes=%" PRIu64 " rx_err=%u tx_err=%u drops=%u stats=%s",
             e->flags,
             (e->flags & IFF_UP) ? ",UP" : "",
             (e->flags & IFF_RUNNING) ? ",RUNNING" : "",
             e->mtu, addrs, e->rx_pkts, e->tx_pkts, e->rx_bytes, e->tx_bytes,
             e->rx_err, e->tx_err, e->rx_drops, e->has_stats ? "if_data64" : "none");
    char name[64];
    snprintf(name, sizeof(name), "iface_%s", e->name);
    report(name, e->seen ? 1 : -1, detail);

    if (e->seen) {
        snprintf(name, sizeof(name), "addr_%s", e->name);
        char ad[192];
        if (e->has_v4 || e->has_v6) {
            snprintf(ad, sizeof(ad), "v4=%s v6=%s",
                     e->has_v4 ? e->v4 : "-", e->has_v6 ? e->v6 : "-");
            report(name, 1, ad);
        } else {
            report(name, 0, "no IPv4/IPv6 address assigned");
        }
    }
}

static bool path_is_regular(const char *path)
{
    struct stat st;
    return stat(path, &st) == 0 && S_ISREG(st.st_mode);
}

static int process_running(const char *name)
{
    int mib[4] = { CTL_KERN, KERN_PROC, KERN_PROC_ALL, 0 };
    size_t len = 0;
    if (sysctl(mib, 4, NULL, &len, NULL, 0) != 0 || len == 0)
        return -1;
    len += sizeof(struct kinfo_proc) * 8;
    char *buf = malloc(len);
    if (!buf)
        return -1;
    if (sysctl(mib, 4, buf, &len, NULL, 0) != 0) {
        free(buf);
        return -1;
    }
    int found = 0;
    size_t count = len / sizeof(struct kinfo_proc);
    struct kinfo_proc *procs = (struct kinfo_proc *)buf;
    for (size_t i = 0; i < count; i++) {
        if (strncmp(procs[i].kp_proc.p_comm, name, MAXCOMLEN) == 0) {
            found = 1;
            break;
        }
    }
    free(buf);
    return found;
}

static void probe_process(const char *proc, const char *check_name)
{
    int rc = process_running(proc);
    if (rc < 0) {
        report(check_name, 0, "process table unavailable");
    } else if (rc > 0) {
        report(check_name, 1, "running");
    } else {
        report(check_name, 0, "not running");
    }
}

static void probe_sockets(void)
{
    static const char *const dirs[] = { "/private/var/run", "/var/run" };
    const char *used = NULL;
    DIR *d = NULL;
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); i++) {
        d = opendir(dirs[i]);
        if (d) {
            used = dirs[i];
            break;
        }
    }
    if (!d) {
        report("socket_gpsd_locationd", 0, "cannot open /private/var/run");
        return;
    }
    char matches[384] = "";
    size_t used_len = 0;
    bool any_socket = false;
    unsigned entries = 0, matched = 0;
    struct dirent *de;
    while ((de = readdir(d)) != NULL) {
        entries++;
        const char *n = de->d_name;
        if (!strcasestr(n, "gps") && !strcasestr(n, "gnss") &&
            !strcasestr(n, "location") && !strcasestr(n, "commcenter"))
            continue;
        char path[512];
        snprintf(path, sizeof(path), "%s/%s", used, n);
        struct stat st;
        bool sock = stat(path, &st) == 0 && S_ISSOCK(st.st_mode);
        matched++;
        if (sock)
            any_socket = true;
        size_t need = strlen(n) + (sock ? 8 : 3);
        if (used_len + need + 1 < sizeof(matches)) {
            int n2 = snprintf(matches + used_len, sizeof(matches) - used_len,
                              "%s%s%s", used_len ? "," : "", n, sock ? "(sock)" : "");
            if (n2 > 0)
                used_len += (size_t)n2;
        }
    }
    closedir(d);
    if (g_verbose)
        printf("NET_GNSS_PROBE_DETAIL run_dir=%s entries=%u matched=%u\n",
               used, entries, matched);
    if (any_socket) {
        report("socket_gpsd_locationd", 1, matches);
    } else if (matched) {
        char detail[512];
        snprintf(detail, sizeof(detail), "matches without socket: %s", matches);
        report("socket_gpsd_locationd", 0, detail);
    } else {
        char detail[256];
        snprintf(detail, sizeof(detail), "no matching entries in %s (entries=%u)",
                 used, entries);
        report("socket_gpsd_locationd", 0, detail);
    }
}

int main(int argc, char **argv)
{
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--verbose") == 0) {
            g_verbose = true;
        } else {
            fprintf(stderr, "usage: %s [--verbose]\n", argv[0]);
            return 2;
        }
    }

    struct IfEntry list[MAX_IFACES];
    size_t count = 0;
    memset(list, 0, sizeof(list));
    add_iface(list, &count, "en0", true);
    add_iface(list, &count, "pdp_ip0", true);

    collect_addresses(list, &count);
    collect_stats64(list, &count);

    for (size_t i = 0; i < count; i++)
        report_interface(&list[i]);

    static const struct { const char *path; const char *name; } binaries[] = {
        { "/usr/libexec/gpsd", "binary_gpsd" },
        { "/usr/libexec/locationd", "binary_locationd" },
        { "/System/Library/Frameworks/CoreTelephony.framework/Support/CommCenter",
          "binary_commcenter" },
    };
    for (size_t i = 0; i < sizeof(binaries) / sizeof(binaries[0]); i++) {
        if (path_is_regular(binaries[i].path))
            report(binaries[i].name, 1, binaries[i].path);
        else
            report(binaries[i].name, -1, "missing");
    }

    probe_process("locationd", "proc_locationd");
    probe_process("gpsd", "proc_gpsd");
    probe_process("CommCenter", "proc_commcenter");

    probe_sockets();

    printf("NET_GNSS_PROBE_SUMMARY pass=%d fail=%d skip=%d\n", g_pass, g_fail, g_skip);
    return g_fail == 0 ? 0 : 1;
}
