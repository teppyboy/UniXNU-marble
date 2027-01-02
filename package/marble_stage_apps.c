// SPDX-License-Identifier: BSD-2-Clause-Patent
/* Stream a ustar/pax archive of /private/var/staged_system_apps onto live Data
 * without writing any xattrs (notably com.apple.decmpfs).
 * Usage:
 *   marble-stage-apps [--root DIR]              (extract tar from stdin)
 *   marble-stage-apps [--root DIR] --verify     (report files/dirs/bytes/xattrs)
 *   marble-stage-apps [--root DIR] --remove     (remove staged tree bottom-up)
 */
#include <arpa/inet.h>
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <netinet/in.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <sys/xattr.h>
#include <unistd.h>

#define DEFAULT_ROOT "/private/var/staged_system_apps"
#define IO_BUF_BYTES (128u * 1024u)

static bool read_full(int fd, void *buf, size_t n) {
    uint8_t *p = (uint8_t *)buf;
    size_t done = 0;
    while (done < n) {
        ssize_t got = read(fd, p + done, n - done);
        if (got < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (got == 0) return false;
        done += (size_t)got;
    }
    return true;
}

static bool write_full(int fd, const void *buf, size_t n) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t done = 0;
    while (done < n) {
        ssize_t put = write(fd, p + done, n - done);
        if (put < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        done += (size_t)put;
    }
    return true;
}

static bool skip_full(int fd, uint64_t n) {
    uint8_t buf[16384];
    while (n > 0) {
        size_t chunk = n < sizeof(buf) ? (size_t)n : sizeof(buf);
        if (!read_full(fd, buf, chunk)) return false;
        n -= chunk;
    }
    return true;
}

static bool parse_octal(const char *s, size_t len, uint64_t *out) {
    uint64_t v = 0;
    size_t i = 0;
    while (i < len && (s[i] == ' ' || s[i] == '\0')) i++;
    if (i == len) { *out = 0; return true; }
    for (; i < len && s[i] != ' ' && s[i] != '\0'; i++) {
        if (s[i] < '0' || s[i] > '7') return false;
        if (v > (UINT64_MAX >> 3)) return false;
        v = (v << 3) | (uint64_t)(s[i] - '0');
    }
    *out = v;
    return true;
}

static bool header_zero(const uint8_t hdr[512]) {
    for (size_t i = 0; i < 512; i++) if (hdr[i] != 0) return false;
    return true;
}

static bool header_checksum_ok(const uint8_t hdr[512]) {
    uint64_t want = 0;
    if (!parse_octal((const char *)hdr + 148, 8, &want)) return false;
    uint64_t sum = 0;
    for (size_t i = 0; i < 512; i++) sum += (i >= 148 && i < 156) ? (uint8_t)' ' : hdr[i];
    return sum == want;
}

static bool safe_rel_path(const char *raw, char *out, size_t cap) {
    if (!raw || !raw[0]) return false;
    while (raw[0] == '.' && raw[1] == '/') raw += 2;
    if (raw[0] == '\0' || strcmp(raw, ".") == 0) {
        if (cap < 2) return false;
        out[0] = '.'; out[1] = '\0';
        return true;
    }
    if (raw[0] == '/') return false;
    size_t n = strlen(raw);
    while (n > 0 && raw[n - 1] == '/') n--;
    if (n == 0 || n >= cap) return false;
    size_t i = 0;
    while (i < n) {
        while (i < n && raw[i] == '/') i++;
        size_t start = i;
        while (i < n && raw[i] != '/') i++;
        size_t seg = i - start;
        if (seg == 2 && raw[start] == '.' && raw[start + 1] == '.') return false;
        if (seg == 1 && raw[start] == '.') return false;
    }
    memcpy(out, raw, n);
    out[n] = '\0';
    return true;
}

static bool parse_pax_records(const char *buf, size_t len,
                              char *path_out, size_t path_cap,
                              char *link_out, size_t link_cap,
                              bool *has_size, uint64_t *size_out,
                              bool *has_uid, uint64_t *uid_out,
                              bool *has_gid, uint64_t *gid_out) {
    size_t pos = 0;
    while (pos < len) {
        size_t rec_len = 0;
        size_t p = pos;
        while (p < len && buf[p] >= '0' && buf[p] <= '9') {
            if (rec_len > (len / 10) + 1) return false;
            rec_len = rec_len * 10 + (size_t)(buf[p] - '0');
            p++;
        }
        if (p == pos || p >= len || buf[p] != ' ' || rec_len == 0 || rec_len > len - pos) return false;
        const char *rec = buf + p + 1;
        size_t rlen = rec_len - (size_t)(p + 1 - pos);
        if (rlen == 0 || rec[rlen - 1] != '\n') return false;
        rlen--;
        const char *eq = memchr(rec, '=', rlen);
        if (!eq) return false;
        size_t klen = (size_t)(eq - rec);
        const char *val = eq + 1;
        size_t vlen = rlen - klen - 1;
        if (klen == 4 && memcmp(rec, "path", 4) == 0) {
            if (vlen == 0 || vlen >= path_cap || memchr(val, '\0', vlen)) return false;
            memcpy(path_out, val, vlen);
            path_out[vlen] = '\0';
        } else if (klen == 8 && memcmp(rec, "linkpath", 8) == 0) {
            if (vlen == 0 || vlen >= link_cap || memchr(val, '\0', vlen)) return false;
            memcpy(link_out, val, vlen);
            link_out[vlen] = '\0';
        } else if (klen == 4 && memcmp(rec, "size", 4) == 0) {
            uint64_t v = 0;
            for (size_t i = 0; i < vlen; i++) {
                if (val[i] < '0' || val[i] > '9' || v > (UINT64_MAX / 10)) return false;
                v = v * 10 + (uint64_t)(val[i] - '0');
            }
            *has_size = true; *size_out = v;
        } else if (klen == 3 && memcmp(rec, "uid", 3) == 0) {
            uint64_t v = 0;
            for (size_t i = 0; i < vlen; i++) {
                if (val[i] < '0' || val[i] > '9' || v > (UINT64_MAX / 10)) return false;
                v = v * 10 + (uint64_t)(val[i] - '0');
            }
            *has_uid = true; *uid_out = v;
        } else if (klen == 3 && memcmp(rec, "gid", 3) == 0) {
            uint64_t v = 0;
            for (size_t i = 0; i < vlen; i++) {
                if (val[i] < '0' || val[i] > '9' || v > (UINT64_MAX / 10)) return false;
                v = v * 10 + (uint64_t)(val[i] - '0');
            }
            *has_gid = true; *gid_out = v;
        }
        /* Ignore SCHILY.xattr.* and timestamps by design: never set xattrs. */
        pos += rec_len;
    }
    return true;
}

static bool mkdir_parents(const char *path, uid_t uid, gid_t gid) {
    char tmp[PATH_MAX];
    size_t n = strlen(path);
    if (n == 0 || n >= sizeof(tmp)) return false;
    memcpy(tmp, path, n + 1);
    for (char *p = tmp + 1; *p; p++) {
        if (*p == '/') {
            *p = '\0';
            struct stat st;
            if (stat(tmp, &st) == 0 && S_ISDIR(st.st_mode)) {
                *p = '/';
                continue;
            }
            if (mkdir(tmp, 0755) != 0 && errno != EEXIST) return false;
            (void)lchown(tmp, uid, gid);
            *p = '/';
        }
    }
    return true;
}

/* Extraction parent creation: every component below root is lstat-checked so
 * a tar cannot create a symlink directory and write later entries through it. */
static bool mkdir_parents_under(const char *root, const char *path, uid_t uid, gid_t gid) {
    size_t rootlen = strlen(root);
    while (rootlen > 1 && root[rootlen - 1] == '/') rootlen--;
    if (strncmp(path, root, rootlen) != 0) return false;
    char sep = path[rootlen];
    if (sep != '\0' && sep != '/') return false;
    char tmp[PATH_MAX];
    size_t n = strlen(path);
    if (n == 0 || n >= sizeof(tmp)) return false;
    memcpy(tmp, path, n + 1);
    /* Start below the root prefix; root itself is created by extract_tar. */
    for (char *p = tmp + rootlen + 1; *p; p++) {
        if (*p == '/') {
            *p = '\0';
            struct stat st;
            if (lstat(tmp, &st) == 0) {
                if (!S_ISDIR(st.st_mode)) return false;
                *p = '/';
                continue;
            }
            if (errno != ENOENT) return false;
            if (mkdir(tmp, 0755) != 0) {
                if (errno != EEXIST) return false;
                if (lstat(tmp, &st) != 0 || !S_ISDIR(st.st_mode)) return false;
            }
            (void)lchown(tmp, uid, gid);
            *p = '/';
        }
    }
    return true;
}

/* Relative symlink targets must lexically resolve inside the extraction root. */
static bool safe_relative_symlink_target(const char *link_rel, const char *target) {
    if (!target || !target[0]) return false;
    if (target[0] == '/') return false;
    if (strlen(target) >= PATH_MAX) return false;
    size_t depth = 0;
    const char *slash = strrchr(link_rel, '/');
    if (slash) {
        for (const char *p = link_rel; p < slash; ) {
            while (p < slash && *p == '/') p++;
            const char *start = p;
            while (p < slash && *p != '/') p++;
            if (p > start) depth++;
        }
    }
    const char *p = target;
    while (*p) {
        const char *start = p;
        while (*p && *p != '/') p++;
        size_t seg = (size_t)(p - start);
        if (seg == 0) return false; /* reject empty components / trailing slash */
        if (seg == 1 && start[0] == '.') {
            /* no-op */
        } else if (seg == 2 && start[0] == '.' && start[1] == '.') {
            if (depth == 0) return false;
            depth--;
        } else {
            depth++;
        }
        if (*p == '/') {
            p++;
            if (*p == '\0') return false;
        }
    }
    return true;
}

/* Absolute symlink targets must be clean and limited to expected RootHide roots. */
static bool safe_absolute_symlink_target(const char *target) {
    if (!target || target[0] != '/') return false;
    size_t len = strlen(target);
    if (len >= PATH_MAX) return false;
    if (len == 1) return true; /* "/" */
    if (target[len - 1] == '/') return false;
    if (strstr(target, "//") != NULL) return false;
    const char *p = target + 1;
    while (*p) {
        const char *start = p;
        while (*p && *p != '/') p++;
        size_t seg = (size_t)(p - start);
        if (seg == 0) return false;
        if ((seg == 1 && start[0] == '.') ||
            (seg == 2 && start[0] == '.' && start[1] == '.')) return false;
        if (*p == '/') p++;
    }
    static const char *const exact[] = {
        "/dev", "/private/var", "/var/jb",
        /* Stock read-only OS targets linked by the RootHide bootstrap. */
        "/System/Library/CoreServices/SystemVersion.plist",
        "/bin/df", "/etc/hosts", "/etc/hosts.equiv", "/private/preboot",
        "/sbin/mount", "/usr/share/zoneinfo", "/usr/share/misc/trace.codes",
        "/var/db/timezone", "/var/run/utmpx",
    };
    for (size_t i = 0; i < sizeof(exact) / sizeof(exact[0]); i++) {
        if (strcmp(target, exact[i]) == 0) return true;
    }
    static const char *const roots[] = {
        "/private/var/", "/var/jb/", "/var/db/timezone/", "/dev/",
    };
    for (size_t i = 0; i < sizeof(roots) / sizeof(roots[0]); i++) {
        if (strncmp(target, roots[i], strlen(roots[i])) == 0) return true;
    }
    return false;
}

static bool safe_symlink_target(const char *link_rel, const char *target) {
    if (!target || !target[0]) return false;
    if (target[0] == '/') return safe_absolute_symlink_target(target);
    return safe_relative_symlink_target(link_rel, target);
}

static int extract_tar(const char *root, bool apply_owner, bool allow_symlinks) {
    bool created_root = false;
    if (mkdir(root, 0755) == 0) {
        created_root = true;
    } else if (errno != EEXIST) {
        fprintf(stderr, "mkdir %s: %s\n", root, strerror(errno));
        return 1;
    } else {
        struct stat st;
        if (lstat(root, &st) != 0 || !S_ISDIR(st.st_mode)) {
            fprintf(stderr, "root %s is not a directory\n", root);
            return 1;
        }
    }
    if (created_root &&
        ((apply_owner && lchown(root, 501, 501) != 0) || chmod(root, 0755) != 0)) {
        fprintf(stderr, "chown/chmod %s: %s\n", root, strerror(errno));
        return 1;
    }
    uint8_t *io = (uint8_t *)malloc(IO_BUF_BYTES);
    if (!io) return 1;

    char pax_path[PATH_MAX], pax_link[PATH_MAX];
    pax_path[0] = '\0'; pax_link[0] = '\0';
    bool has_pax_path = false, has_pax_link = false, has_pax_size = false, has_pax_uid = false, has_pax_gid = false;
    uint64_t pax_size = 0, pax_uid = 0, pax_gid = 0;
    uint64_t dirs = 0, files = 0, links = 0, bytes = 0;
    uint8_t hdr[512];
    int rc = 0;

    while (read_full(STDIN_FILENO, hdr, sizeof(hdr))) {
        if (header_zero(hdr)) break;
        if (!header_checksum_ok(hdr)) {
            fprintf(stderr, "bad tar header checksum\n");
            rc = 1; break;
        }
        uint64_t mode = 0, uid = 0, gid = 0, size = 0;
        if (!parse_octal((const char *)hdr + 100, 8, &mode) ||
            !parse_octal((const char *)hdr + 108, 8, &uid) ||
            !parse_octal((const char *)hdr + 116, 8, &gid) ||
            !parse_octal((const char *)hdr + 124, 12, &size)) {
            fprintf(stderr, "bad tar numeric field\n");
            rc = 1; break;
        }
        uint8_t type = hdr[156];
        if (type == 'x') {
            if (size > 65536) { fprintf(stderr, "oversized pax header\n"); rc = 1; break; }
            char *pbuf = (char *)malloc((size_t)size + 1);
            if (!pbuf) { rc = 1; break; }
            bool ok = (size == 0 || read_full(STDIN_FILENO, pbuf, (size_t)size));
            if (ok) pbuf[size] = '\0';
            uint64_t pad = (512 - (size % 512)) % 512;
            if (ok && pad) ok = skip_full(STDIN_FILENO, pad);
            if (!ok || !parse_pax_records(pbuf, (size_t)size, pax_path, sizeof(pax_path),
                                          pax_link, sizeof(pax_link),
                                          &has_pax_size, &pax_size, &has_pax_uid, &pax_uid,
                                          &has_pax_gid, &pax_gid)) {
                free(pbuf);
                fprintf(stderr, "invalid pax header\n");
                rc = 1; break;
            }
            if (pax_path[0]) has_pax_path = true;
            if (pax_link[0]) has_pax_link = true;
            free(pbuf);
            continue;
        }
        if (type == 'g') {
            uint64_t pad = (512 - (size % 512)) % 512;
            if (!skip_full(STDIN_FILENO, size + pad)) { rc = 1; break; }
            continue;
        }

        char raw[PATH_MAX];
        if (has_pax_path) {
            strlcpy(raw, pax_path, sizeof(raw));
        } else {
            char name[101], prefix[156];
            memcpy(name, hdr, 100); name[100] = '\0';
            memcpy(prefix, hdr + 345, 155); prefix[155] = '\0';
            if (prefix[0]) snprintf(raw, sizeof(raw), "%s/%s", prefix, name);
            else strlcpy(raw, name, sizeof(raw));
        }
        if (has_pax_size) size = pax_size;
        if (has_pax_uid) uid = pax_uid;
        if (has_pax_gid) gid = pax_gid;
        pax_path[0] = '\0';
        has_pax_path = has_pax_size = has_pax_uid = has_pax_gid = false;
        pax_size = pax_uid = pax_gid = 0;

        char rel[PATH_MAX];
        if (!safe_rel_path(raw, rel, sizeof(rel))) {
            fprintf(stderr, "rejected path: %s\n", raw);
            rc = 1; break;
        }
        char full[PATH_MAX];
        if (strcmp(rel, ".") == 0) {
            strlcpy(full, root, sizeof(full));
        } else {
            int len = snprintf(full, sizeof(full), "%s/%s", root, rel);
            if (len < 0 || (size_t)len >= sizeof(full)) {
                fprintf(stderr, "path too long: %s\n", rel);
                rc = 1; break;
            }
        }
        mode_t perm = (mode_t)(mode & 0777u);
        uint64_t pad = (512 - (size % 512)) % 512;

        if (type == '5') {
            if (strcmp(rel, ".") != 0 && !mkdir_parents_under(root, full, 501, 501)) {
                fprintf(stderr, "mkdir_parents %s: %s\n", full, strerror(errno));
                rc = 1; break;
            }
            if (mkdir(full, 0755) != 0) {
                if (errno != EEXIST) {
                    fprintf(stderr, "mkdir %s: %s\n", full, strerror(errno));
                    rc = 1; break;
                }
                struct stat dsb;
                if (lstat(full, &dsb) != 0 || !S_ISDIR(dsb.st_mode)) {
                    fprintf(stderr, "mkdir %s: existing entry is not a directory\n", full);
                    rc = 1; break;
                }
            }
            if ((apply_owner && lchown(full, (uid_t)uid, (gid_t)gid) != 0) || chmod(full, perm ? perm : 0755) != 0) {
                fprintf(stderr, "chown/chmod dir %s: %s\n", full, strerror(errno));
                rc = 1; break;
            }
            if (pad && !skip_full(STDIN_FILENO, pad)) { rc = 1; break; }
            dirs++;
        } else if (type == '0' || type == '\0') {
            if (!mkdir_parents_under(root, full, 501, 501)) {
                fprintf(stderr, "mkdir_parents %s: %s\n", full, strerror(errno));
                rc = 1; break;
            }
            (void)unlink(full);
            int fd = open(full, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0644);
            if (fd < 0) {
                fprintf(stderr, "open %s: %s\n", full, strerror(errno));
                rc = 1; break;
            }
            uint64_t rem = size;
            bool ok = true;
            while (rem > 0) {
                size_t chunk = rem < IO_BUF_BYTES ? (size_t)rem : IO_BUF_BYTES;
                if (!read_full(STDIN_FILENO, io, chunk) || !write_full(fd, io, chunk)) {
                    ok = false; break;
                }
                rem -= chunk;
            }
            if (ok && ((apply_owner && fchown(fd, (uid_t)uid, (gid_t)gid) != 0) || fchmod(fd, perm) != 0)) {
                fprintf(stderr, "fchown/fchmod %s: %s\n", full, strerror(errno));
                ok = false;
            }
            if (close(fd) != 0) ok = false;
            if (!ok) { rc = 1; break; }
            if (pad && !skip_full(STDIN_FILENO, pad)) { rc = 1; break; }
            files++;
            bytes += size;
        } else if (type == '2' && allow_symlinks) {
            if (!mkdir_parents_under(root, full, 0, 0)) {
                fprintf(stderr, "mkdir_parents %s: %s\n", full, strerror(errno));
                rc = 1; break;
            }
            char target[PATH_MAX];
            if (has_pax_link) {
                strlcpy(target, pax_link, sizeof(target));
            } else {
                memcpy(target, hdr + 157, 100);
                target[100] = '\0';
            }
            has_pax_link = false;
            pax_link[0] = '\0';
            if (!safe_symlink_target(rel, target)) {
                fprintf(stderr, "rejected symlink target %s -> %s\n", rel, target);
                rc = 1; break;
            }
            (void)unlink(full);
            if (symlink(target, full) != 0) {
                fprintf(stderr, "symlink %s -> %s: %s\n", full, target, strerror(errno));
                rc = 1; break;
            }
            if (apply_owner) (void)lchown(full, (uid_t)uid, (gid_t)gid);
            if (pad && !skip_full(STDIN_FILENO, pad)) { rc = 1; break; }
            links++;
        } else if (type == '1') {
            char raw_target[PATH_MAX], rel_target[PATH_MAX], full_target[PATH_MAX];
            if (has_pax_link) {
                strlcpy(raw_target, pax_link, sizeof(raw_target));
            } else {
                memcpy(raw_target, hdr + 157, 100);
                raw_target[100] = '\0';
            }
            has_pax_link = false;
            pax_link[0] = '\0';
            if (!safe_rel_path(raw_target, rel_target, sizeof(rel_target)) || strcmp(rel_target, ".") == 0) {
                fprintf(stderr, "rejected hardlink target: %s\n", raw_target);
                rc = 1; break;
            }
            int tlen = snprintf(full_target, sizeof(full_target), "%s/%s", root, rel_target);
            if (tlen < 0 || (size_t)tlen >= sizeof(full_target)) {
                fprintf(stderr, "hardlink target too long: %s\n", rel_target);
                rc = 1; break;
            }
            struct stat tsb;
            errno = 0;
            if (lstat(full_target, &tsb) != 0 || !S_ISREG(tsb.st_mode)) {
                fprintf(stderr, "invalid hardlink target %s: %s\n", rel_target,
                        errno ? strerror(errno) : "not a regular file");
                rc = 1; break;
            }
            if (!mkdir_parents_under(root, full, apply_owner ? tsb.st_uid : 0, apply_owner ? tsb.st_gid : 0)) {
                fprintf(stderr, "mkdir_parents %s: %s\n", full, strerror(errno));
                rc = 1; break;
            }
            (void)unlink(full);
            if (link(full_target, full) != 0) {
                fprintf(stderr, "link %s -> %s: %s\n", full, full_target, strerror(errno));
                rc = 1; break;
            }
            if (pad && !skip_full(STDIN_FILENO, pad)) { rc = 1; break; }
            files++;
        } else {
            fprintf(stderr, "rejected tar entry type '%c' for %s\n", (char)type, rel);
            rc = 1; break;
        }
        has_pax_link = false;
        pax_link[0] = '\0';
    }
    free(io);
    if (!rc) {
        printf("EXTRACTED dirs=%llu files=%llu links=%llu bytes=%llu\n",
               (unsigned long long)dirs, (unsigned long long)files,
               (unsigned long long)links, (unsigned long long)bytes);
    }
    return rc;
}

struct Stats {
    uint64_t dirs, files, bytes, xattrs, other;
};

static int walk_verify(const char *path, struct Stats *st) {
    struct stat sb;
    if (lstat(path, &sb) != 0) {
        fprintf(stderr, "lstat %s: %s\n", path, strerror(errno));
        return 1;
    }
    ssize_t xl = listxattr(path, NULL, 0, XATTR_NOFOLLOW);
    if (xl > 0) st->xattrs++;
    if (S_ISDIR(sb.st_mode)) {
        st->dirs++;
        DIR *d = opendir(path);
        if (!d) { fprintf(stderr, "opendir %s: %s\n", path, strerror(errno)); return 1; }
        struct dirent *de;
        int rc = 0;
        while ((de = readdir(d)) != NULL) {
            if (!strcmp(de->d_name, ".") || !strcmp(de->d_name, "..")) continue;
            char child[PATH_MAX];
            int len = snprintf(child, sizeof(child), "%s/%s", path, de->d_name);
            if (len < 0 || (size_t)len >= sizeof(child)) { rc = 1; break; }
            if (walk_verify(child, st) != 0) { rc = 1; break; }
        }
        closedir(d);
        return rc;
    }
    if (S_ISREG(sb.st_mode)) {
        st->files++;
        st->bytes += (uint64_t)sb.st_size;
        return 0;
    }
    st->other++;
    return 0;
}

static int walk_remove(const char *path, bool remove_self) {
    struct stat sb;
    if (lstat(path, &sb) != 0) {
        if (errno == ENOENT) return 0;
        fprintf(stderr, "lstat %s: %s\n", path, strerror(errno));
        return 1;
    }
    if (!S_ISDIR(sb.st_mode)) {
        if (unlink(path) != 0) { fprintf(stderr, "unlink %s: %s\n", path, strerror(errno)); return 1; }
        return 0;
    }
    DIR *d = opendir(path);
    if (!d) { fprintf(stderr, "opendir %s: %s\n", path, strerror(errno)); return 1; }
    struct dirent *de;
    int rc = 0;
    while ((de = readdir(d)) != NULL) {
        if (!strcmp(de->d_name, ".") || !strcmp(de->d_name, "..")) continue;
        char child[PATH_MAX];
        int len = snprintf(child, sizeof(child), "%s/%s", path, de->d_name);
        if (len < 0 || (size_t)len >= sizeof(child)) { rc = 1; break; }
        if (walk_remove(child, true) != 0) { rc = 1; break; }
    }
    closedir(d);
    if (!rc && remove_self && rmdir(path) != 0) {
        fprintf(stderr, "rmdir %s: %s\n", path, strerror(errno));
        return 1;
    }
    return rc;
}

static int cmd_put(const char *path, mode_t mode, uid_t uid, gid_t gid, bool apply_owner) {
    if (!mkdir_parents(path, apply_owner ? uid : 0, apply_owner ? gid : 0)) {
        fprintf(stderr, "mkdir_parents %s: %s\n", path, strerror(errno));
        return 1;
    }
    char tmp[PATH_MAX];
    int n = snprintf(tmp, sizeof(tmp), "%s.tmp.%d", path, (int)getpid());
    if (n < 0 || (size_t)n >= sizeof(tmp)) return 1;
    (void)unlink(tmp);
    int fd = open(tmp, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600);
    if (fd < 0) { fprintf(stderr, "open %s: %s\n", tmp, strerror(errno)); return 1; }
    uint8_t *io = (uint8_t *)malloc(IO_BUF_BYTES);
    if (!io) { close(fd); (void)unlink(tmp); return 1; }
    uint64_t total = 0;
    bool ok = true;
    for (;;) {
        ssize_t got = read(STDIN_FILENO, io, IO_BUF_BYTES);
        if (got < 0) { if (errno == EINTR) continue; ok = false; break; }
        if (got == 0) break;
        if (!write_full(fd, io, (size_t)got)) { ok = false; break; }
        total += (uint64_t)got;
    }
    free(io);
    if (ok && ((apply_owner && fchown(fd, uid, gid) != 0) || fchmod(fd, mode) != 0 || fsync(fd) != 0)) {
        fprintf(stderr, "finalize %s: %s\n", tmp, strerror(errno));
        ok = false;
    }
    if (close(fd) != 0) ok = false;
    if (!ok || rename(tmp, path) != 0) {
        if (ok) fprintf(stderr, "rename %s -> %s: %s\n", tmp, path, strerror(errno));
        (void)unlink(tmp);
        return 1;
    }
    printf("PUT path=%s bytes=%llu\n", path, (unsigned long long)total);
    return 0;
}

static int cmd_cat(const char *path) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) { fprintf(stderr, "open %s: %s\n", path, strerror(errno)); return 1; }
    uint8_t *io = (uint8_t *)malloc(IO_BUF_BYTES);
    if (!io) { close(fd); return 1; }
    int rc = 0;
    for (;;) {
        ssize_t got = read(fd, io, IO_BUF_BYTES);
        if (got < 0) { if (errno == EINTR) continue; rc = 1; break; }
        if (got == 0) break;
        if (!write_full(STDOUT_FILENO, io, (size_t)got)) { rc = 1; break; }
    }
    free(io);
    close(fd);
    return rc;
}

static int cmd_ls(const char *dir) {
    DIR *d = opendir(dir);
    if (!d) { fprintf(stderr, "opendir %s: %s\n", dir, strerror(errno)); return 1; }
    struct dirent *de;
    while ((de = readdir(d)) != NULL) {
        if (!strcmp(de->d_name, ".") || !strcmp(de->d_name, "..")) continue;
        char child[PATH_MAX];
        int len = snprintf(child, sizeof(child), "%s/%s", dir, de->d_name);
        if (len < 0 || (size_t)len >= sizeof(child)) continue;
        struct stat sb;
        if (lstat(child, &sb) != 0) { printf("? %s\n", de->d_name); continue; }
        char linkbuf[PATH_MAX];
        if (S_ISLNK(sb.st_mode)) {
            ssize_t lr = readlink(child, linkbuf, sizeof(linkbuf) - 1);
            if (lr >= 0) linkbuf[lr] = '\0'; else strlcpy(linkbuf, "?", sizeof(linkbuf));
            printf("l%04o %u:%u %lld %s -> %s\n",
                   (unsigned)(sb.st_mode & 07777), sb.st_uid, sb.st_gid,
                   (long long)sb.st_size, de->d_name, linkbuf);
        } else {
            char kind = S_ISDIR(sb.st_mode) ? 'd' : (S_ISREG(sb.st_mode) ? '-' : (S_ISCHR(sb.st_mode) ? 'c' : '?'));
            printf("%c%04o %u:%u %lld %s\n", kind,
                   (unsigned)(sb.st_mode & 07777), sb.st_uid, sb.st_gid,
                   (long long)sb.st_size, de->d_name);
        }
    }
    closedir(d);
    return 0;
}

static int cmd_http_get(int port, const char *path) {
    if (port < 1 || port > 65535) return 2;
    int s = socket(AF_INET, SOCK_STREAM, 0);
    if (s < 0) { perror("socket"); return 1; }
    struct timeval tv = {5, 0};
    (void)setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    (void)setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)port);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (connect(s, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        fprintf(stderr, "connect 127.0.0.1:%d: %s\n", port, strerror(errno));
        close(s);
        return 1;
    }
    char req[1024];
    int n = snprintf(req, sizeof(req), "GET %s HTTP/1.0\r\nHost: 127.0.0.1:%d\r\nConnection: close\r\n\r\n", path, port);
    if (n < 0 || (size_t)n >= sizeof(req) || !write_full(s, req, (size_t)n)) { close(s); return 1; }
    uint8_t buf[8192];
    for (;;) {
        ssize_t got = read(s, buf, sizeof(buf));
        if (got < 0) { if (errno == EINTR) continue; close(s); return 1; }
        if (got == 0) break;
        if (!write_full(STDOUT_FILENO, buf, (size_t)got)) { close(s); return 1; }
    }
    close(s);
    return 0;
}

static int cmd_dlopen(const char *path, const char *sym) {
    void *h = dlopen(path, RTLD_NOW | RTLD_LOCAL);
    if (!h) { fprintf(stderr, "dlopen(%s): %s\n", path, dlerror()); return 1; }
    if (sym) {
        void *p = dlsym(h, sym);
        if (!p) { fprintf(stderr, "dlsym(%s): %s\n", sym, dlerror()); dlclose(h); return 1; }
        printf("DLOPEN_OK %s sym=%s=%p\n", path, sym, p);
    } else {
        printf("DLOPEN_OK %s handle=%p\n", path, h);
    }
    dlclose(h);
    return 0;
}

static int cmd_sysctl(const char *name) {
    size_t len = 0;
    if (sysctlbyname(name, NULL, &len, NULL, 0) != 0) {
        fprintf(stderr, "sysctlbyname(%s): %s\n", name, strerror(errno));
        return 1;
    }
    if (len == 0) return 0;
    char *buf = (char *)calloc(1, len + 1);
    if (!buf) return 1;
    if (sysctlbyname(name, buf, &len, NULL, 0) != 0) {
        fprintf(stderr, "sysctlbyname(%s): %s\n", name, strerror(errno));
        free(buf);
        return 1;
    }
    buf[len] = '\0';
    printf("%s\n", buf);
    free(buf);
    return 0;
}

int main(int argc, char **argv) {
    const char *root = DEFAULT_ROOT;
    bool apply_owner = true;
    bool allow_symlinks = false;
    int mode = 0; /* 0 = extract, 1 = verify, 2 = remove */
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--put") && i + 1 < argc) {
            const char *path = argv[++i];
            mode_t pm = (i + 1 < argc) ? (mode_t)strtoul(argv[++i], NULL, 8) : 0644;
            uid_t pu = (i + 1 < argc) ? (uid_t)strtoul(argv[++i], NULL, 10) : 0;
            gid_t pg = (i + 1 < argc) ? (gid_t)strtoul(argv[++i], NULL, 10) : 0;
            return cmd_put(path, pm, pu, pg, apply_owner);
        } else if (!strcmp(argv[i], "--cat") && i + 1 < argc) {
            return cmd_cat(argv[++i]);
        } else if (!strcmp(argv[i], "--ls") && i + 1 < argc) {
            return cmd_ls(argv[++i]);
        } else if (!strcmp(argv[i], "--mkdir") && i + 1 < argc) {
            const char *path = argv[++i];
            mode_t pm = (i + 1 < argc) ? (mode_t)strtoul(argv[++i], NULL, 8) : 0755;
            uid_t pu = (i + 1 < argc) ? (uid_t)strtoul(argv[++i], NULL, 10) : 0;
            gid_t pg = (i + 1 < argc) ? (gid_t)strtoul(argv[++i], NULL, 10) : 0;
            if (!mkdir_parents(path, apply_owner ? pu : 0, apply_owner ? pg : 0)) return 1;
            if (mkdir(path, pm) != 0 && errno != EEXIST) { perror("mkdir"); return 1; }
            if ((apply_owner && lchown(path, pu, pg) != 0) || chmod(path, pm) != 0) { perror("chown/chmod"); return 1; }
            printf("MKDIR %s\n", path);
            return 0;
        } else if (!strcmp(argv[i], "--rm") && i + 1 < argc) {
            return walk_remove(argv[++i], true);
        } else if (!strcmp(argv[i], "--http-get") && i + 2 < argc) {
            return cmd_http_get(atoi(argv[i + 1]), argv[i + 2]);
        } else if (!strcmp(argv[i], "--dlopen") && i + 1 < argc) {
            return cmd_dlopen(argv[i + 1], (i + 2 < argc) ? argv[i + 2] : NULL);
        } else if (!strcmp(argv[i], "--sysctl") && i + 1 < argc) {
            return cmd_sysctl(argv[++i]);
        } else if (!strcmp(argv[i], "--root") && i + 1 < argc) {
            root = argv[++i];
        } else if (!strcmp(argv[i], "--verify")) {
            mode = 1;
        } else if (!strcmp(argv[i], "--remove")) {
            mode = 2;
        } else if (!strcmp(argv[i], "--no-chown")) {
            apply_owner = false;
        } else if (!strcmp(argv[i], "--allow-symlinks")) {
            allow_symlinks = true;
        } else {
            fprintf(stderr, "usage: %s [--root DIR] [--no-chown] [--allow-symlinks] [--verify|--remove] | --put|--cat|--ls|--mkdir|--rm|--http-get|--dlopen|--sysctl\n", argv[0]);
            return 2;
        }
    }
    if (mode == 1) {
        struct Stats st = {0};
        if (walk_verify(root, &st) != 0) return 1;
        printf("VERIFY dirs=%llu files=%llu bytes=%llu xattrs=%llu other=%llu\n",
               (unsigned long long)st.dirs, (unsigned long long)st.files,
               (unsigned long long)st.bytes, (unsigned long long)st.xattrs,
               (unsigned long long)st.other);
        return (st.xattrs || st.other) ? 1 : 0;
    }
    if (mode == 2) {
        if (walk_remove(root, false) != 0) return 1;
        printf("REMOVED children of %s\n", root);
        return 0;
    }
    return extract_tar(root, apply_owner, allow_symlinks);
}
