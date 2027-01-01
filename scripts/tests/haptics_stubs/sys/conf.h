#ifndef MARBLE_TEST_SYS_CONF_H
#define MARBLE_TEST_SYS_CONF_H
#include <sys/types.h>
#ifdef __cplusplus
extern "C" {
#endif
struct proc; struct uio; struct tty; struct buf;
struct cdevsw {
    int (*d_open)(dev_t, int, int, struct proc *);
    int (*d_close)(dev_t, int, int, struct proc *);
    int (*d_read)(dev_t, struct uio *, int);
    int (*d_write)(dev_t, struct uio *, int);
    int (*d_ioctl)(dev_t, unsigned long, void *, int, struct proc *);
    int (*d_stop)(struct tty *, int);
    int (*d_reset)(int);
    void *d_ttys;
    int (*d_select)(dev_t, int, void *, struct proc *);
    int (*d_mmap)(dev_t, int, void *, int, struct proc *);
    int (*d_strategy)(struct buf *);
    int (*d_reserved_1)(dev_t);
    int (*d_reserved_2)(dev_t, int);
    int d_type;
};
int cdevsw_add(int index, struct cdevsw *csw);
int eno_rdwrt(dev_t, struct uio *, int);
int eno_ioctl(dev_t, unsigned long, void *, int, struct proc *);
int eno_stop(struct tty *, int);
int eno_reset(int);
int eno_select(dev_t, int, void *, struct proc *);
int eno_mmap(dev_t, int, void *, int, struct proc *);
int eno_strat(struct buf *);
int eno_getc(dev_t);
int eno_putc(dev_t, int);
#ifndef makedev
#define makedev(x, y) ((dev_t)(((x) << 8) | (y)))
#endif
#ifdef __cplusplus
}
#endif
#endif
