// SPDX-License-Identifier: BSD-2-Clause-Patent
/* Minimal SFTP v3 server for UniXNU-marble's dropbear LAN SSH.
 *
 * Stock iOS has no OpenSSH sftp-server, and the Procursus bootstrap does not
 * ship one either. Dropbear only forwards the "sftp" subsystem request to a
 * configured executable, so this small server implements the core SFTP v3
 * operations needed by OpenSSH sftp and scp (which speaks SFTP by default
 * since OpenSSH 9). It runs as root on stdin/stdout with the caller's cwd. */
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

#define SFTP_MAX_PACKET  (256u * 1024u)
#define SFTP_MAX_PATH    4096u
#define SFTP_MAX_HANDLES 128

enum {
    SSH_FXP_INIT = 1,
    SSH_FXP_VERSION = 2,
    SSH_FXP_OPEN = 3,
    SSH_FXP_CLOSE = 4,
    SSH_FXP_READ = 5,
    SSH_FXP_WRITE = 6,
    SSH_FXP_LSTAT = 7,
    SSH_FXP_FSTAT = 8,
    SSH_FXP_SETSTAT = 9,
    SSH_FXP_FSETSTAT = 10,
    SSH_FXP_OPENDIR = 11,
    SSH_FXP_READDIR = 12,
    SSH_FXP_REMOVE = 13,
    SSH_FXP_MKDIR = 14,
    SSH_FXP_RMDIR = 15,
    SSH_FXP_REALPATH = 16,
    SSH_FXP_STAT = 17,
    SSH_FXP_RENAME = 18,
    SSH_FXP_READLINK = 19,
    SSH_FXP_SYMLINK = 20,
    SSH_FXP_STATUS = 101,
    SSH_FXP_HANDLE = 102,
    SSH_FXP_DATA = 103,
    SSH_FXP_NAME = 104,
    SSH_FXP_ATTRS = 105,
    SSH_FXP_EXTENDED = 200,
};

enum {
    SSH_FX_OK = 0,
    SSH_FX_EOF = 1,
    SSH_FX_NO_SUCH_FILE = 2,
    SSH_FX_PERMISSION_DENIED = 3,
    SSH_FX_FAILURE = 4,
    SSH_FX_BAD_MESSAGE = 5,
    SSH_FX_OP_UNSUPPORTED = 8,
};

enum {
    SSH_FILEXFER_ATTR_SIZE = 0x00000001,
    SSH_FILEXFER_ATTR_UIDGID = 0x00000002,
    SSH_FILEXFER_ATTR_PERMISSIONS = 0x00000004,
    SSH_FILEXFER_ATTR_ACMODTIME = 0x00000008,
    SSH_FILEXFER_ATTR_EXTENDED = 0x80000000,
};

enum {
    SSH_FXF_READ = 0x00000001,
    SSH_FXF_WRITE = 0x00000002,
    SSH_FXF_APPEND = 0x00000004,
    SSH_FXF_CREAT = 0x00000008,
    SSH_FXF_TRUNC = 0x00000010,
    SSH_FXF_EXCL = 0x00000020,
};

typedef struct {
    uint8_t *data;
    size_t len;
    size_t cap;
} Buf;

static void *xmalloc(size_t n)
{
    void *p = malloc(n ? n : 1);
    if (!p) _exit(1);
    return p;
}

static void *xrealloc(void *p, size_t n)
{
    void *q = realloc(p, n ? n : 1);
    if (!q) _exit(1);
    return q;
}

static void buf_reserve(Buf *b, size_t add)
{
    if (b->len + add <= b->cap)
        return;
    size_t cap = b->cap ? b->cap : 256;
    while (cap < b->len + add)
        cap *= 2;
    b->data = xrealloc(b->data, cap);
    b->cap = cap;
}

static void buf_init(Buf *b)
{
    b->data = NULL;
    b->len = 0;
    b->cap = 0;
}

static void buf_free(Buf *b)
{
    free(b->data);
    b->data = NULL;
    b->len = 0;
    b->cap = 0;
}

static void put_u32(Buf *b, uint32_t v)
{
    buf_reserve(b, 4);
    b->data[b->len++] = (uint8_t)(v >> 24);
    b->data[b->len++] = (uint8_t)(v >> 16);
    b->data[b->len++] = (uint8_t)(v >> 8);
    b->data[b->len++] = (uint8_t)v;
}

static void put_u64(Buf *b, uint64_t v)
{
    put_u32(b, (uint32_t)(v >> 32));
    put_u32(b, (uint32_t)v);
}

static void put_data(Buf *b, const void *data, size_t len)
{
    if (!len)
        return;
    buf_reserve(b, len);
    memcpy(b->data + b->len, data, len);
    b->len += len;
}

static void put_string(Buf *b, const char *s)
{
    size_t len = strlen(s);
    put_u32(b, (uint32_t)len);
    put_data(b, s, len);
}

static void put_bytes(Buf *b, const uint8_t *data, uint32_t len)
{
    put_u32(b, len);
    put_data(b, data, len);
}

typedef struct {
    const uint8_t *p;
    size_t len;
    size_t off;
    bool ok;
} Reader;

static uint32_t rd_u32(Reader *r)
{
    if (r->off + 4 > r->len) {
        r->ok = false;
        return 0;
    }
    uint32_t v = ((uint32_t)r->p[r->off] << 24) |
                 ((uint32_t)r->p[r->off + 1] << 16) |
                 ((uint32_t)r->p[r->off + 2] << 8) |
                 (uint32_t)r->p[r->off + 3];
    r->off += 4;
    return v;
}

static uint64_t rd_u64(Reader *r)
{
    uint64_t hi = rd_u32(r);
    uint64_t lo = rd_u32(r);
    return (hi << 32) | lo;
}

static const uint8_t *rd_data(Reader *r, size_t len)
{
    if (len > r->len - r->off) {
        r->ok = false;
        return NULL;
    }
    const uint8_t *p = r->p + r->off;
    r->off += len;
    return p;
}

static const uint8_t *rd_bytes(Reader *r, uint32_t *len_out)
{
    uint32_t len = rd_u32(r);
    if (!r->ok)
        return NULL;
    const uint8_t *p = rd_data(r, len);
    if (!r->ok)
        return NULL;
    if (len_out)
        *len_out = len;
    return p;
}

static bool rd_string(Reader *r, char *out, size_t cap)
{
    uint32_t len = rd_u32(r);
    if (!r->ok)
        return false;
    const uint8_t *p = rd_data(r, len);
    if (!r->ok || !p || (size_t)len + 1 > cap) {
        r->ok = false;
        return false;
    }
    memcpy(out, p, len);
    out[len] = '\0';
    return true;
}

static bool write_full(int fd, const void *data, size_t len)
{
    const uint8_t *p = data;
    size_t done = 0;
    while (done < len) {
        ssize_t n = write(fd, p + done, len - done);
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

/* Returns 1 on a packet, 0 on clean EOF, -1 on error. */
static int read_packet(uint8_t **packet_out, uint32_t *len_out)
{
    uint8_t header[4];
    size_t done = 0;
    while (done < sizeof(header)) {
        ssize_t n = read(0, header + done, sizeof(header) - done);
        if (n == 0)
            return done == 0 ? 0 : -1;
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return -1;
        }
        done += (size_t)n;
    }
    uint32_t len = ((uint32_t)header[0] << 24) |
                   ((uint32_t)header[1] << 16) |
                   ((uint32_t)header[2] << 8) |
                   (uint32_t)header[3];
    if (len < 1 || len > SFTP_MAX_PACKET)
        return -1;
    uint8_t *packet = xmalloc(len);
    done = 0;
    while (done < len) {
        ssize_t n = read(0, packet + done, len - done);
        if (n == 0) {
            free(packet);
            return -1;
        }
        if (n < 0) {
            if (errno == EINTR)
                continue;
            free(packet);
            return -1;
        }
        done += (size_t)n;
    }
    *packet_out = packet;
    *len_out = len;
    return 1;
}

static bool send_packet(uint8_t type, const Buf *payload)
{
    uint32_t len = (uint32_t)(payload ? payload->len : 0) + 1;
    uint8_t header[5] = {
        (uint8_t)(len >> 24),
        (uint8_t)(len >> 16),
        (uint8_t)(len >> 8),
        (uint8_t)len,
        type,
    };
    if (!write_full(1, header, sizeof(header)))
        return false;
    if (payload && payload->len && !write_full(1, payload->data, payload->len))
        return false;
    return true;
}

static int status_for_errno(int err)
{
    switch (err) {
    case ENOENT:
    case ENOTDIR:
        return SSH_FX_NO_SUCH_FILE;
    case EACCES:
    case EPERM:
        return SSH_FX_PERMISSION_DENIED;
    case EOPNOTSUPP:
    case ENOSYS:
        return SSH_FX_OP_UNSUPPORTED;
    default:
        return SSH_FX_FAILURE;
    }
}

static void send_status(uint32_t id, int code, const char *message)
{
    Buf b;
    buf_init(&b);
    put_u32(&b, id);
    put_u32(&b, (uint32_t)code);
    put_string(&b, message ? message : "");
    put_string(&b, "");
    send_packet(SSH_FXP_STATUS, &b);
    buf_free(&b);
}

static void send_errno(uint32_t id, int err)
{
    send_status(id, status_for_errno(err), strerror(err));
}

static void put_attrs(Buf *b, const struct stat *st)
{
    if (!st) {
        put_u32(b, 0);
        return;
    }
    uint32_t flags = SSH_FILEXFER_ATTR_SIZE | SSH_FILEXFER_ATTR_UIDGID |
                     SSH_FILEXFER_ATTR_PERMISSIONS | SSH_FILEXFER_ATTR_ACMODTIME;
    put_u32(b, flags);
    put_u64(b, (uint64_t)st->st_size);
    put_u32(b, (uint32_t)st->st_uid);
    put_u32(b, (uint32_t)st->st_gid);
    put_u32(b, (uint32_t)st->st_mode);
    put_u32(b, (uint32_t)st->st_atime);
    put_u32(b, (uint32_t)st->st_mtime);
}

static void send_attrs(uint32_t id, const struct stat *st)
{
    Buf b;
    buf_init(&b);
    put_u32(&b, id);
    put_attrs(&b, st);
    send_packet(SSH_FXP_ATTRS, &b);
    buf_free(&b);
}

static void format_longname(char *out, size_t cap, const struct stat *st, const char *name)
{
    char mode[11];
    mode[0] = S_ISDIR(st->st_mode) ? 'd' :
              S_ISLNK(st->st_mode) ? 'l' :
              S_ISCHR(st->st_mode) ? 'c' :
              S_ISBLK(st->st_mode) ? 'b' :
              S_ISFIFO(st->st_mode) ? 'p' :
              S_ISSOCK(st->st_mode) ? 's' : '-';
    static const char rwx[] = "rwx";
    for (int i = 0; i < 9; ++i)
        mode[1 + i] = (st->st_mode & (1u << (8 - i))) ? rwx[i % 3] : '-';
    mode[10] = '\0';
    char timebuf[32];
    time_t now = time(NULL);
    time_t mt = st->st_mtime;
    struct tm tmv;
    if (localtime_r(&mt, &tmv)) {
        const char *fmt = (now - mt > 15552000 || mt - now > 0) ? "%b %e  %Y" : "%b %e %H:%M";
        strftime(timebuf, sizeof(timebuf), fmt, &tmv);
    } else {
        snprintf(timebuf, sizeof(timebuf), "Jan  1 00:00");
    }
    snprintf(out, cap, "%s %3lu %-8u %-8u %10llu %s %s",
             mode, (unsigned long)st->st_nlink, (unsigned)st->st_uid,
             (unsigned)st->st_gid, (unsigned long long)st->st_size,
             timebuf, name);
}

static void send_name(uint32_t id, const char *name, const struct stat *st)
{
    char longname[SFTP_MAX_PATH + 128];
    format_longname(longname, sizeof(longname), st, name);
    Buf b;
    buf_init(&b);
    put_u32(&b, id);
    put_u32(&b, 1);
    put_string(&b, name);
    put_string(&b, longname);
    put_attrs(&b, st);
    send_packet(SSH_FXP_NAME, &b);
    buf_free(&b);
}

typedef struct {
    uint32_t flags;
    uint64_t size;
    uint32_t uid;
    uint32_t gid;
    uint32_t perm;
    uint32_t atime;
    uint32_t mtime;
} Attrs;

static void decode_attrs(Reader *r, Attrs *a)
{
    memset(a, 0, sizeof(*a));
    a->flags = rd_u32(r);
    if (a->flags & SSH_FILEXFER_ATTR_SIZE)
        a->size = rd_u64(r);
    if (a->flags & SSH_FILEXFER_ATTR_UIDGID) {
        a->uid = rd_u32(r);
        a->gid = rd_u32(r);
    }
    if (a->flags & SSH_FILEXFER_ATTR_PERMISSIONS)
        a->perm = rd_u32(r);
    if (a->flags & SSH_FILEXFER_ATTR_ACMODTIME) {
        a->atime = rd_u32(r);
        a->mtime = rd_u32(r);
    }
    if (a->flags & SSH_FILEXFER_ATTR_EXTENDED) {
        uint32_t count = rd_u32(r);
        for (uint32_t i = 0; i < count && r->ok; ++i) {
            uint32_t ignored = 0;
            rd_bytes(r, &ignored);
            rd_bytes(r, &ignored);
        }
    }
}

static int apply_attrs_path(const char *path, const Attrs *a)
{
    if (a->flags & SSH_FILEXFER_ATTR_UIDGID) {
        if (chown(path, (uid_t)a->uid, (gid_t)a->gid) != 0)
            return -1;
    }
    if (a->flags & SSH_FILEXFER_ATTR_PERMISSIONS) {
        if (chmod(path, (mode_t)(a->perm & 07777u)) != 0)
            return -1;
    }
    if (a->flags & SSH_FILEXFER_ATTR_SIZE) {
        if (truncate(path, (off_t)a->size) != 0)
            return -1;
    }
    if (a->flags & SSH_FILEXFER_ATTR_ACMODTIME) {
        struct timeval tv[2];
        tv[0].tv_sec = (time_t)a->atime;
        tv[0].tv_usec = 0;
        tv[1].tv_sec = (time_t)a->mtime;
        tv[1].tv_usec = 0;
        if (utimes(path, tv) != 0)
            return -1;
    }
    return 0;
}

static int apply_attrs_fd(int fd, const Attrs *a)
{
    if (a->flags & SSH_FILEXFER_ATTR_UIDGID) {
        if (fchown(fd, (uid_t)a->uid, (gid_t)a->gid) != 0)
            return -1;
    }
    if (a->flags & SSH_FILEXFER_ATTR_PERMISSIONS) {
        if (fchmod(fd, (mode_t)(a->perm & 07777u)) != 0)
            return -1;
    }
    if (a->flags & SSH_FILEXFER_ATTR_SIZE) {
        if (ftruncate(fd, (off_t)a->size) != 0)
            return -1;
    }
    if (a->flags & SSH_FILEXFER_ATTR_ACMODTIME) {
        struct timeval tv[2];
        tv[0].tv_sec = (time_t)a->atime;
        tv[0].tv_usec = 0;
        tv[1].tv_sec = (time_t)a->mtime;
        tv[1].tv_usec = 0;
        if (futimes(fd, tv) != 0)
            return -1;
    }
    return 0;
}

typedef struct {
    bool used;
    bool is_dir;
    int fd;
    DIR *dir;
    char *path;
} Handle;

static Handle handles[SFTP_MAX_HANDLES];

static int handle_alloc(void)
{
    for (int i = 0; i < SFTP_MAX_HANDLES; ++i) {
        if (!handles[i].used) {
            memset(&handles[i], 0, sizeof(handles[i]));
            handles[i].used = true;
            handles[i].fd = -1;
            return i;
        }
    }
    return -1;
}

static Handle *handle_get(uint32_t id)
{
    if (id >= SFTP_MAX_HANDLES || !handles[id].used)
        return NULL;
    return &handles[id];
}

static void handle_free(Handle *h)
{
    if (!h || !h->used)
        return;
    if (h->is_dir && h->dir)
        closedir(h->dir);
    else if (h->fd >= 0)
        close(h->fd);
    free(h->path);
    memset(h, 0, sizeof(*h));
    h->fd = -1;
}

static uint32_t read_handle_id(Reader *r)
{
    uint32_t len = 0;
    const uint8_t *p = rd_bytes(r, &len);
    if (!r->ok || !p || len != 4) {
        r->ok = false;
        return UINT32_MAX;
    }
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static void send_handle(uint32_t id, uint32_t handle_id)
{
    uint8_t h[4] = {
        (uint8_t)(handle_id >> 24),
        (uint8_t)(handle_id >> 16),
        (uint8_t)(handle_id >> 8),
        (uint8_t)handle_id,
    };
    Buf b;
    buf_init(&b);
    put_u32(&b, id);
    put_bytes(&b, h, 4);
    send_packet(SSH_FXP_HANDLE, &b);
    buf_free(&b);
}

static void handle_init(Reader *r)
{
    uint32_t version = rd_u32(r);
    (void)version;
    Buf b;
    buf_init(&b);
    put_u32(&b, 3);
    put_string(&b, "posix-rename@openssh.com");
    put_string(&b, "1");
    put_string(&b, "fsync@openssh.com");
    put_string(&b, "1");
    send_packet(SSH_FXP_VERSION, &b);
    buf_free(&b);
}

static void handle_realpath(uint32_t id, Reader *r)
{
    char path[SFTP_MAX_PATH];
    if (!rd_string(r, path, sizeof(path))) {
        send_status(id, SSH_FX_BAD_MESSAGE, "invalid path");
        return;
    }
    char resolved[SFTP_MAX_PATH];
    if (!realpath(path, resolved)) {
        send_errno(id, errno);
        return;
    }
    struct stat st;
    const struct stat *stp = stat(resolved, &st) == 0 ? &st : NULL;
    send_name(id, resolved, stp);
}

static void handle_stat(uint32_t id, Reader *r, bool follow)
{
    char path[SFTP_MAX_PATH];
    if (!rd_string(r, path, sizeof(path))) {
        send_status(id, SSH_FX_BAD_MESSAGE, "invalid path");
        return;
    }
    struct stat st;
    int rc = follow ? stat(path, &st) : lstat(path, &st);
    if (rc != 0) {
        send_errno(id, errno);
        return;
    }
    send_attrs(id, &st);
}

static void handle_open(uint32_t id, Reader *r)
{
    char path[SFTP_MAX_PATH];
    if (!rd_string(r, path, sizeof(path))) {
        send_status(id, SSH_FX_BAD_MESSAGE, "invalid path");
        return;
    }
    uint32_t pflags = rd_u32(r);
    Attrs attrs;
    decode_attrs(r, &attrs);
    if (!r->ok) {
        send_status(id, SSH_FX_BAD_MESSAGE, "invalid open request");
        return;
    }
    int flags = 0;
    bool want_read = (pflags & SSH_FXF_READ) != 0;
    bool want_write = (pflags & SSH_FXF_WRITE) != 0;
    if (want_read && want_write)
        flags |= O_RDWR;
    else if (want_write)
        flags |= O_WRONLY;
    else
        flags |= O_RDONLY;
    if (pflags & SSH_FXF_APPEND) flags |= O_APPEND;
    if (pflags & SSH_FXF_CREAT) flags |= O_CREAT;
    if (pflags & SSH_FXF_TRUNC) flags |= O_TRUNC;
    if (pflags & SSH_FXF_EXCL) flags |= O_EXCL;
    mode_t mode = (attrs.flags & SSH_FILEXFER_ATTR_PERMISSIONS)
                      ? (mode_t)(attrs.perm & 07777u) : (mode_t)0666;
    int fd = open(path, flags, mode);
    if (fd < 0) {
        send_errno(id, errno);
        return;
    }
    int slot = handle_alloc();
    if (slot < 0) {
        close(fd);
        send_status(id, SSH_FX_FAILURE, "too many open handles");
        return;
    }
    handles[slot].fd = fd;
    send_handle(id, (uint32_t)slot);
}

static void handle_close(uint32_t id, Reader *r)
{
    uint32_t hid = read_handle_id(r);
    Handle *h = r->ok ? handle_get(hid) : NULL;
    if (!h) {
        send_status(id, SSH_FX_FAILURE, "invalid handle");
        return;
    }
    handle_free(h);
    send_status(id, SSH_FX_OK, "");
}

static void handle_read(uint32_t id, Reader *r)
{
    uint32_t hid = read_handle_id(r);
    uint64_t offset = rd_u64(r);
    uint32_t len = rd_u32(r);
    Handle *h = r->ok ? handle_get(hid) : NULL;
    if (!h || h->is_dir) {
        send_status(id, SSH_FX_FAILURE, "invalid read handle");
        return;
    }
    if (len > SFTP_MAX_PACKET - 1024)
        len = SFTP_MAX_PACKET - 1024;
    uint8_t *data = xmalloc(len);
    ssize_t n = pread(h->fd, data, len, (off_t)offset);
    if (n < 0) {
        int err = errno;
        free(data);
        send_errno(id, err);
        return;
    }
    if (n == 0) {
        free(data);
        send_status(id, SSH_FX_EOF, "");
        return;
    }
    Buf b;
    buf_init(&b);
    put_u32(&b, id);
    put_bytes(&b, data, (uint32_t)n);
    send_packet(SSH_FXP_DATA, &b);
    buf_free(&b);
    free(data);
}

static void handle_write(uint32_t id, Reader *r)
{
    uint32_t hid = read_handle_id(r);
    uint64_t offset = rd_u64(r);
    uint32_t len = 0;
    const uint8_t *data = rd_bytes(r, &len);
    Handle *h = r->ok ? handle_get(hid) : NULL;
    if (!h || h->is_dir || !data) {
        send_status(id, SSH_FX_FAILURE, "invalid write handle");
        return;
    }
    size_t done = 0;
    while (done < len) {
        ssize_t n = pwrite(h->fd, data + done, len - done, (off_t)(offset + done));
        if (n < 0) {
            if (errno == EINTR)
                continue;
            send_errno(id, errno);
            return;
        }
        if (n == 0) {
            send_status(id, SSH_FX_FAILURE, "short write");
            return;
        }
        done += (size_t)n;
    }
    send_status(id, SSH_FX_OK, "");
}

static void handle_fstat(uint32_t id, Reader *r)
{
    uint32_t hid = read_handle_id(r);
    Handle *h = r->ok ? handle_get(hid) : NULL;
    if (!h || h->is_dir) {
        send_status(id, SSH_FX_FAILURE, "invalid handle");
        return;
    }
    struct stat st;
    if (fstat(h->fd, &st) != 0) {
        send_errno(id, errno);
        return;
    }
    send_attrs(id, &st);
}

static void handle_setstat(uint32_t id, Reader *r)
{
    char path[SFTP_MAX_PATH];
    if (!rd_string(r, path, sizeof(path))) {
        send_status(id, SSH_FX_BAD_MESSAGE, "invalid path");
        return;
    }
    Attrs attrs;
    decode_attrs(r, &attrs);
    if (!r->ok) {
        send_status(id, SSH_FX_BAD_MESSAGE, "invalid attrs");
        return;
    }
    if (apply_attrs_path(path, &attrs) != 0) {
        send_errno(id, errno);
        return;
    }
    send_status(id, SSH_FX_OK, "");
}

static void handle_fsetstat(uint32_t id, Reader *r)
{
    uint32_t hid = read_handle_id(r);
    Attrs attrs;
    decode_attrs(r, &attrs);
    Handle *h = r->ok ? handle_get(hid) : NULL;
    if (!h || h->is_dir) {
        send_status(id, SSH_FX_FAILURE, "invalid handle");
        return;
    }
    if (apply_attrs_fd(h->fd, &attrs) != 0) {
        send_errno(id, errno);
        return;
    }
    send_status(id, SSH_FX_OK, "");
}

static void handle_opendir(uint32_t id, Reader *r)
{
    char path[SFTP_MAX_PATH];
    if (!rd_string(r, path, sizeof(path))) {
        send_status(id, SSH_FX_BAD_MESSAGE, "invalid path");
        return;
    }
    DIR *dir = opendir(path);
    if (!dir) {
        send_errno(id, errno);
        return;
    }
    int slot = handle_alloc();
    if (slot < 0) {
        closedir(dir);
        send_status(id, SSH_FX_FAILURE, "too many open handles");
        return;
    }
    handles[slot].is_dir = true;
    handles[slot].dir = dir;
    handles[slot].path = xmalloc(strlen(path) + 1);
    strcpy(handles[slot].path, path);
    send_handle(id, (uint32_t)slot);
}

static void handle_readdir(uint32_t id, Reader *r)
{
    uint32_t hid = read_handle_id(r);
    Handle *h = r->ok ? handle_get(hid) : NULL;
    if (!h || !h->is_dir || !h->dir) {
        send_status(id, SSH_FX_FAILURE, "invalid directory handle");
        return;
    }
    struct dirent *entry;
    while ((entry = readdir(h->dir)) != NULL) {
        if (strcmp(entry->d_name, ".") == 0 || strcmp(entry->d_name, "..") == 0)
            continue;
        char child[SFTP_MAX_PATH];
        int n = snprintf(child, sizeof(child), "%s/%s", h->path, entry->d_name);
        if (n <= 0 || (size_t)n >= sizeof(child))
            continue;
        struct stat st;
        if (lstat(child, &st) != 0)
            continue;
        send_name(id, entry->d_name, &st);
        return;
    }
    send_status(id, SSH_FX_EOF, "");
}

static void handle_simple_path(uint32_t id, Reader *r, int op)
{
    char path[SFTP_MAX_PATH];
    if (!rd_string(r, path, sizeof(path))) {
        send_status(id, SSH_FX_BAD_MESSAGE, "invalid path");
        return;
    }
    int rc;
    if (op == SSH_FXP_REMOVE) rc = unlink(path);
    else if (op == SSH_FXP_RMDIR) rc = rmdir(path);
    else {
        send_status(id, SSH_FX_OP_UNSUPPORTED, "unsupported operation");
        return;
    }
    if (rc != 0) {
        send_errno(id, errno);
        return;
    }
    send_status(id, SSH_FX_OK, "");
}

static void handle_mkdir(uint32_t id, Reader *r)
{
    char path[SFTP_MAX_PATH];
    if (!rd_string(r, path, sizeof(path))) {
        send_status(id, SSH_FX_BAD_MESSAGE, "invalid path");
        return;
    }
    Attrs attrs;
    decode_attrs(r, &attrs);
    if (!r->ok) {
        send_status(id, SSH_FX_BAD_MESSAGE, "invalid attrs");
        return;
    }
    mode_t mode = (attrs.flags & SSH_FILEXFER_ATTR_PERMISSIONS)
                      ? (mode_t)(attrs.perm & 07777u) : (mode_t)0777;
    if (mkdir(path, mode) != 0) {
        send_errno(id, errno);
        return;
    }
    send_status(id, SSH_FX_OK, "");
}

static void handle_rename(uint32_t id, Reader *r)
{
    char oldpath[SFTP_MAX_PATH];
    char newpath[SFTP_MAX_PATH];
    if (!rd_string(r, oldpath, sizeof(oldpath)) ||
        !rd_string(r, newpath, sizeof(newpath))) {
        send_status(id, SSH_FX_BAD_MESSAGE, "invalid rename paths");
        return;
    }
    if (rename(oldpath, newpath) != 0) {
        send_errno(id, errno);
        return;
    }
    send_status(id, SSH_FX_OK, "");
}

static void handle_readlink(uint32_t id, Reader *r)
{
    char path[SFTP_MAX_PATH];
    if (!rd_string(r, path, sizeof(path))) {
        send_status(id, SSH_FX_BAD_MESSAGE, "invalid path");
        return;
    }
    char target[SFTP_MAX_PATH];
    ssize_t n = readlink(path, target, sizeof(target) - 1);
    if (n < 0) {
        send_errno(id, errno);
        return;
    }
    target[n] = '\0';
    send_name(id, target, NULL);
}

static void handle_extended(uint32_t id, Reader *r)
{
    char ext[128];
    if (!rd_string(r, ext, sizeof(ext))) {
        send_status(id, SSH_FX_BAD_MESSAGE, "invalid extension");
        return;
    }
    if (strcmp(ext, "posix-rename@openssh.com") == 0) {
        char oldpath[SFTP_MAX_PATH];
        char newpath[SFTP_MAX_PATH];
        if (!rd_string(r, oldpath, sizeof(oldpath)) ||
            !rd_string(r, newpath, sizeof(newpath))) {
            send_status(id, SSH_FX_BAD_MESSAGE, "invalid rename paths");
            return;
        }
        if (rename(oldpath, newpath) != 0) {
            send_errno(id, errno);
            return;
        }
        send_status(id, SSH_FX_OK, "");
        return;
    }
    if (strcmp(ext, "fsync@openssh.com") == 0) {
        uint32_t hid = read_handle_id(r);
        Handle *h = r->ok ? handle_get(hid) : NULL;
        if (!h || h->is_dir) {
            send_status(id, SSH_FX_FAILURE, "invalid handle");
            return;
        }
        if (fsync(h->fd) != 0) {
            send_errno(id, errno);
            return;
        }
        send_status(id, SSH_FX_OK, "");
        return;
    }
    send_status(id, SSH_FX_OP_UNSUPPORTED, "unsupported extension");
}

int main(void)
{
    umask(0022);
    signal(SIGPIPE, SIG_IGN);
    for (int i = 0; i < SFTP_MAX_HANDLES; ++i)
        handles[i].fd = -1;

    uint8_t *packet = NULL;
    uint32_t len = 0;
    int rc;
    while ((rc = read_packet(&packet, &len)) == 1) {
        uint8_t type = packet[0];
        Reader r = { packet + 1, len - 1, 0, true };
        if (type == SSH_FXP_INIT) {
            handle_init(&r);
            free(packet);
            continue;
        }
        uint32_t id = rd_u32(&r);
        if (!r.ok) {
            free(packet);
            continue;
        }
        switch (type) {
        case SSH_FXP_REALPATH:
            handle_realpath(id, &r);
            break;
        case SSH_FXP_STAT:
            handle_stat(id, &r, true);
            break;
        case SSH_FXP_LSTAT:
            handle_stat(id, &r, false);
            break;
        case SSH_FXP_FSTAT:
            handle_fstat(id, &r);
            break;
        case SSH_FXP_OPEN:
            handle_open(id, &r);
            break;
        case SSH_FXP_CLOSE:
            handle_close(id, &r);
            break;
        case SSH_FXP_READ:
            handle_read(id, &r);
            break;
        case SSH_FXP_WRITE:
            handle_write(id, &r);
            break;
        case SSH_FXP_SETSTAT:
            handle_setstat(id, &r);
            break;
        case SSH_FXP_FSETSTAT:
            handle_fsetstat(id, &r);
            break;
        case SSH_FXP_OPENDIR:
            handle_opendir(id, &r);
            break;
        case SSH_FXP_READDIR:
            handle_readdir(id, &r);
            break;
        case SSH_FXP_REMOVE:
        case SSH_FXP_RMDIR:
            handle_simple_path(id, &r, (int)type);
            break;
        case SSH_FXP_MKDIR:
            handle_mkdir(id, &r);
            break;
        case SSH_FXP_RENAME:
            handle_rename(id, &r);
            break;
        case SSH_FXP_READLINK:
            handle_readlink(id, &r);
            break;
        case SSH_FXP_SYMLINK:
            send_status(id, SSH_FX_OP_UNSUPPORTED, "symlink unsupported");
            break;
        case SSH_FXP_EXTENDED:
            handle_extended(id, &r);
            break;
        default:
            send_status(id, SSH_FX_OP_UNSUPPORTED, "unsupported request");
            break;
        }
        free(packet);
    }
    return rc == 0 ? 0 : 1;
}
