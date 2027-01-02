// SPDX-License-Identifier: BSD-2-Clause-Patent
/* Stream a ustar/pax archive of /private/var/staged_system_apps onto live Data
 * without writing any xattrs (notably com.apple.decmpfs).
 * Usage:
 *   marble-stage-apps [--root DIR]              (extract tar from stdin)
 *   marble-stage-apps [--root DIR] --verify     (report files/dirs/bytes/xattrs)
 *   marble-stage-apps [--root DIR] --remove     (remove staged tree bottom-up)
 */
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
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
            if (mkdir(tmp, 0755) != 0 && errno != EEXIST) return false;
            (void)lchown(tmp, uid, gid);
            *p = '/';
        }
    }
    return true;
}

static int extract_tar(const char *root, bool apply_owner) {
    if (mkdir(root, 0755) != 0 && errno != EEXIST) {
        fprintf(stderr, "mkdir %s: %s\n", root, strerror(errno));
        return 1;
    }
    if ((apply_owner && lchown(root, 501, 501) != 0) || chmod(root, 0755) != 0) {
        fprintf(stderr, "chown/chmod %s: %s\n", root, strerror(errno));
        return 1;
    }
    uint8_t *io = (uint8_t *)malloc(IO_BUF_BYTES);
    if (!io) return 1;

    char pax_path[PATH_MAX];
    bool has_pax_path = false, has_pax_size = false, has_pax_uid = false, has_pax_gid = false;
    uint64_t pax_size = 0, pax_uid = 0, pax_gid = 0;
    uint64_t dirs = 0, files = 0, bytes = 0;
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
                                          &has_pax_size, &pax_size, &has_pax_uid, &pax_uid,
                                          &has_pax_gid, &pax_gid)) {
                free(pbuf);
                fprintf(stderr, "invalid pax header\n");
                rc = 1; break;
            }
            if (pax_path[0]) has_pax_path = true;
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
            if (strcmp(rel, ".") != 0 && !mkdir_parents(full, 501, 501)) {
                fprintf(stderr, "mkdir_parents %s: %s\n", full, strerror(errno));
                rc = 1; break;
            }
            if (mkdir(full, 0755) != 0 && errno != EEXIST) {
                fprintf(stderr, "mkdir %s: %s\n", full, strerror(errno));
                rc = 1; break;
            }
            if ((apply_owner && lchown(full, (uid_t)uid, (gid_t)gid) != 0) || chmod(full, perm ? perm : 0755) != 0) {
                fprintf(stderr, "chown/chmod dir %s: %s\n", full, strerror(errno));
                rc = 1; break;
            }
            if (pad && !skip_full(STDIN_FILENO, pad)) { rc = 1; break; }
            dirs++;
        } else if (type == '0' || type == '\0') {
            if (!mkdir_parents(full, 501, 501)) {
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
        } else {
            fprintf(stderr, "rejected tar entry type '%c' for %s\n", (char)type, rel);
            rc = 1; break;
        }
    }
    free(io);
    if (!rc) {
        printf("EXTRACTED dirs=%llu files=%llu bytes=%llu\n",
               (unsigned long long)dirs, (unsigned long long)files, (unsigned long long)bytes);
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

int main(int argc, char **argv) {
    const char *root = DEFAULT_ROOT;
    bool apply_owner = true;
    int mode = 0; /* 0 = extract, 1 = verify, 2 = remove */
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--root") && i + 1 < argc) {
            root = argv[++i];
        } else if (!strcmp(argv[i], "--verify")) {
            mode = 1;
        } else if (!strcmp(argv[i], "--remove")) {
            mode = 2;
        } else if (!strcmp(argv[i], "--no-chown")) {
            apply_owner = false;
        } else {
            fprintf(stderr, "usage: %s [--root DIR] [--no-chown] [--verify|--remove]\n", argv[0]);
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
    return extract_tar(root, apply_owner);
}
