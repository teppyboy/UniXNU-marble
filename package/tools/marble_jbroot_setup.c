// SPDX-License-Identifier: BSD-2-Clause-Patent
/* RootHide jbrand persistence helper for marble.
 *
 * Discovers the single valid primary container under
 * /private/var/containers/Bundle/Application and the single valid secondary
 * container under /private/var/mobile/Containers/Shared/AppGroup, requires the
 * same brand, then creates:
 *   /private/var/db/marble                 mode 0700 root:root
 *   /private/var/db/marble/jbrand          16 uppercase hex + '\n', 0600 root:root
 *   /private/var/db/marble/jbroot ->       /private/var/containers/Bundle/Application/.jbroot-<...>
 *
 * Fails closed on zero/multiple/mismatched containers, symlinks at managed
 * paths, or I/O errors. --root DIR prefixes filesystem access for host tests;
 * symlink targets always use the real device absolute path.
 */
#define _DARWIN_C_SOURCE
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
#include <unistd.h>

#define JBROOT_PREFIX     ".jbroot-"
#define JBROOT_PREFIX_LEN 8u
#define JBROOT_NAME_LEN   24u

#define PRIMARY_DIR   "/private/var/containers/Bundle/Application"
#define SECONDARY_DIR "/private/var/mobile/Containers/Shared/AppGroup"
#define MARBLE_DB_DIR "/private/var/db/marble"

typedef struct {
    char name[JBROOT_NAME_LEN + 1];
    uint64_t brand;
} jbroot_entry;

static bool hex_nibble(char c, uint8_t *out)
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

static bool valid_name(const char *name, uint64_t *out_brand)
{
    if (!name || strlen(name) != JBROOT_NAME_LEN)
        return false;
    if (memcmp(name, JBROOT_PREFIX, JBROOT_PREFIX_LEN) != 0)
        return false;
    uint64_t val = 0;
    for (unsigned i = 0; i < 16u; ++i) {
        uint8_t nib = 0;
        if (!hex_nibble(name[JBROOT_PREFIX_LEN + i], &nib))
            return false;
        val = (val << 4) | nib;
    }
    if (val == 0)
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

static bool join_path(char *out, size_t cap, const char *root, const char *suffix)
{
    int n = snprintf(out, cap, "%s%s", root, suffix);
    return n > 0 && (size_t)n < cap;
}

static int scan_container(const char *dir_path, const char *label, jbroot_entry *out)
{
    DIR *dir = opendir(dir_path);
    if (!dir) {
        fprintf(stderr, "marble-jbroot-setup: cannot open %s: %s\n", dir_path, strerror(errno));
        return -1;
    }
    bool found = false;
    jbroot_entry entry = {0};
    struct dirent *de;
    while ((de = readdir(dir)) != NULL) {
        uint64_t brand = 0;
        if (!valid_name(de->d_name, &brand))
            continue;
        if (found) {
            fprintf(stderr, "marble-jbroot-setup: multiple valid %s containers\n", label);
            closedir(dir);
            return -1;
        }
        found = true;
        memcpy(entry.name, de->d_name, sizeof(entry.name));
        entry.brand = brand;
    }
    closedir(dir);
    if (!found) {
        fprintf(stderr, "marble-jbroot-setup: no valid %s container\n", label);
        return -1;
    }
    *out = entry;
    return 0;
}

static int fix_owner(int fd, const char *path)
{
    if (fchown(fd, 0, 0) == 0)
        return 0;
    if (geteuid() != 0 && errno == EPERM)
        return 0;
    fprintf(stderr, "marble-jbroot-setup: fchown %s: %s\n", path, strerror(errno));
    return -1;
}

static int ensure_marble_dir(const char *path)
{
    struct stat st;
    if (lstat(path, &st) == 0) {
        if (!S_ISDIR(st.st_mode)) {
            fprintf(stderr, "marble-jbroot-setup: %s is not a directory\n", path);
            return -1;
        }
    } else if (errno == ENOENT) {
        if (mkdir(path, 0700) != 0) {
            fprintf(stderr, "marble-jbroot-setup: mkdir %s: %s\n", path, strerror(errno));
            return -1;
        }
    } else {
        fprintf(stderr, "marble-jbroot-setup: lstat %s: %s\n", path, strerror(errno));
        return -1;
    }
    int fd = open(path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
    if (fd < 0) {
        fprintf(stderr, "marble-jbroot-setup: open %s: %s\n", path, strerror(errno));
        return -1;
    }
    int rc = 0;
    if (fchmod(fd, 0700) != 0) {
        fprintf(stderr, "marble-jbroot-setup: fchmod %s: %s\n", path, strerror(errno));
        rc = -1;
    }
    if (rc == 0 && fix_owner(fd, path) != 0)
        rc = -1;
    close(fd);
    return rc;
}

static bool write_all(int fd, const char *buf, size_t len)
{
    size_t done = 0;
    while (done < len) {
        ssize_t n = write(fd, buf + done, len - done);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return false;
        }
        if (n == 0)
            return false;
        done += (size_t)n;
    }
    return true;
}

static bool read_all(int fd, char *buf, size_t cap, size_t *out_len)
{
    size_t done = 0;
    while (done < cap) {
        ssize_t n = read(fd, buf + done, cap - done);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return false;
        }
        if (n == 0)
            break;
        done += (size_t)n;
    }
    *out_len = done;
    return true;
}

static int ensure_jbrand(int dir_fd, const char *dir_path, uint64_t brand)
{
    char expected[18];
    int n = snprintf(expected, sizeof(expected), "%016llX\n", (unsigned long long)brand);
    if (n != 17) {
        fprintf(stderr, "marble-jbroot-setup: invalid brand format\n");
        return -1;
    }
    char path[PATH_MAX];
    if (!join_path(path, sizeof(path), dir_path, "/jbrand")) {
        fprintf(stderr, "marble-jbroot-setup: jbrand path too long\n");
        return -1;
    }
    struct stat st;
    if (lstat(path, &st) == 0) {
        if (S_ISLNK(st.st_mode) || !S_ISREG(st.st_mode)) {
            fprintf(stderr, "marble-jbroot-setup: %s is not a regular file\n", path);
            return -1;
        }
        int fd = open(path, O_RDONLY | O_NOFOLLOW);
        if (fd < 0) {
            fprintf(stderr, "marble-jbroot-setup: open %s: %s\n", path, strerror(errno));
            return -1;
        }
        char buf[32];
        size_t len = 0;
        bool read_ok = read_all(fd, buf, sizeof(buf), &len);
        if (!read_ok) {
            fprintf(stderr, "marble-jbroot-setup: read %s: %s\n", path, strerror(errno));
            close(fd);
            return -1;
        }
        if (len == 17 && memcmp(buf, expected, 17) == 0) {
            int rc = 0;
            if (fchmod(fd, 0600) != 0) {
                fprintf(stderr, "marble-jbroot-setup: fchmod %s: %s\n", path, strerror(errno));
                rc = -1;
            }
            if (rc == 0 && fix_owner(fd, path) != 0)
                rc = -1;
            close(fd);
            return rc;
        }
        close(fd);
    } else if (errno != ENOENT) {
        fprintf(stderr, "marble-jbroot-setup: lstat %s: %s\n", path, strerror(errno));
        return -1;
    }

    char tmp[64];
    int tmp_fd = -1;
    for (unsigned attempt = 0; attempt < 100u; ++attempt) {
        snprintf(tmp, sizeof(tmp), ".jbrand.tmp.%d.%u", (int)getpid(), attempt);
        tmp_fd = openat(dir_fd, tmp, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600);
        if (tmp_fd >= 0)
            break;
        if (errno != EEXIST) {
            fprintf(stderr, "marble-jbroot-setup: create temp jbrand: %s\n", strerror(errno));
            return -1;
        }
    }
    if (tmp_fd < 0) {
        fprintf(stderr, "marble-jbroot-setup: cannot allocate temp jbrand\n");
        return -1;
    }
    int rc = 0;
    if (!write_all(tmp_fd, expected, 17)) {
        fprintf(stderr, "marble-jbroot-setup: write temp jbrand: %s\n", strerror(errno));
        rc = -1;
    }
    if (rc == 0 && fchmod(tmp_fd, 0600) != 0) {
        fprintf(stderr, "marble-jbroot-setup: fchmod temp jbrand: %s\n", strerror(errno));
        rc = -1;
    }
    if (rc == 0 && fix_owner(tmp_fd, path) != 0)
        rc = -1;
    if (rc == 0 && fsync(tmp_fd) != 0) {
        fprintf(stderr, "marble-jbroot-setup: fsync temp jbrand: %s\n", strerror(errno));
        rc = -1;
    }
    close(tmp_fd);
    if (rc == 0 && renameat(dir_fd, tmp, dir_fd, "jbrand") != 0) {
        fprintf(stderr, "marble-jbroot-setup: rename jbrand: %s\n", strerror(errno));
        rc = -1;
    }
    if (rc != 0)
        unlinkat(dir_fd, tmp, 0);
    if (rc == 0 && fsync(dir_fd) != 0) {
        fprintf(stderr, "marble-jbroot-setup: fsync dir: %s\n", strerror(errno));
        rc = -1;
    }
    return rc;
}

static int ensure_jbroot_symlink(int dir_fd, const char *dir_path, const char *target)
{
    char path[PATH_MAX];
    if (!join_path(path, sizeof(path), dir_path, "/jbroot")) {
        fprintf(stderr, "marble-jbroot-setup: jbroot path too long\n");
        return -1;
    }
    struct stat st;
    if (lstat(path, &st) == 0) {
        if (!S_ISLNK(st.st_mode)) {
            fprintf(stderr, "marble-jbroot-setup: %s is not a symlink\n", path);
            return -1;
        }
        char existing[PATH_MAX];
        ssize_t len = readlink(path, existing, sizeof(existing) - 1);
        if (len < 0) {
            fprintf(stderr, "marble-jbroot-setup: readlink %s: %s\n", path, strerror(errno));
            return -1;
        }
        existing[len] = '\0';
        if (strcmp(existing, target) == 0)
            return 0;
    } else if (errno != ENOENT) {
        fprintf(stderr, "marble-jbroot-setup: lstat %s: %s\n", path, strerror(errno));
        return -1;
    }

    char tmp[64];
    int rc = -1;
    for (unsigned attempt = 0; attempt < 100u; ++attempt) {
        snprintf(tmp, sizeof(tmp), ".jbroot.tmp.%d.%u", (int)getpid(), attempt);
        if (symlinkat(target, dir_fd, tmp) == 0) {
            rc = 0;
            break;
        }
        if (errno != EEXIST) {
            fprintf(stderr, "marble-jbroot-setup: symlink temp jbroot: %s\n", strerror(errno));
            return -1;
        }
    }
    if (rc != 0) {
        fprintf(stderr, "marble-jbroot-setup: cannot allocate temp jbroot symlink\n");
        return -1;
    }
    if (renameat(dir_fd, tmp, dir_fd, "jbroot") != 0) {
        fprintf(stderr, "marble-jbroot-setup: rename jbroot symlink: %s\n", strerror(errno));
        unlinkat(dir_fd, tmp, 0);
        return -1;
    }
    return 0;
}

int main(int argc, char **argv)
{
    const char *root = "";
    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--root") == 0 && i + 1 < argc) {
            root = argv[++i];
        } else {
            fprintf(stderr, "usage: %s [--root DIR]\n", argv[0]);
            return 2;
        }
    }
    size_t root_len = strlen(root);
    while (root_len > 0 && root[root_len - 1] == '/')
        --root_len;
    char root_buf[PATH_MAX];
    if (root_len >= sizeof(root_buf)) {
        fprintf(stderr, "marble-jbroot-setup: root path too long\n");
        return 2;
    }
    memcpy(root_buf, root, root_len);
    root_buf[root_len] = '\0';

    char primary_dir[PATH_MAX];
    char secondary_dir[PATH_MAX];
    char db_dir[PATH_MAX];
    if (!join_path(primary_dir, sizeof(primary_dir), root_buf, PRIMARY_DIR) ||
        !join_path(secondary_dir, sizeof(secondary_dir), root_buf, SECONDARY_DIR) ||
        !join_path(db_dir, sizeof(db_dir), root_buf, MARBLE_DB_DIR)) {
        fprintf(stderr, "marble-jbroot-setup: path too long\n");
        return 1;
    }

    jbroot_entry primary, secondary;
    if (scan_container(primary_dir, "primary", &primary) != 0 ||
        scan_container(secondary_dir, "secondary", &secondary) != 0)
        return 1;
    if (primary.brand != secondary.brand) {
        fprintf(stderr, "marble-jbroot-setup: primary/secondary brand mismatch\n");
        return 1;
    }

    if (ensure_marble_dir(db_dir) != 0)
        return 1;
    int dir_fd = open(db_dir, O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
    if (dir_fd < 0) {
        fprintf(stderr, "marble-jbroot-setup: open %s: %s\n", db_dir, strerror(errno));
        return 1;
    }

    char target[PATH_MAX];
    int n = snprintf(target, sizeof(target), "%s/%s", PRIMARY_DIR, primary.name);
    if (n <= 0 || (size_t)n >= sizeof(target)) {
        fprintf(stderr, "marble-jbroot-setup: symlink target too long\n");
        close(dir_fd);
        return 1;
    }
    int rc = ensure_jbrand(dir_fd, db_dir, primary.brand);
    if (rc == 0)
        rc = ensure_jbroot_symlink(dir_fd, db_dir, target);
    close(dir_fd);
    if (rc != 0)
        return 1;

    printf("marble-jbroot-setup: jbrand=%s jbroot=%s\n", primary.name + JBROOT_PREFIX_LEN, target);
    return 0;
}
