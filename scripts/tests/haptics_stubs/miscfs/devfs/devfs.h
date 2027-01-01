#ifndef MARBLE_TEST_DEVFS_H
#define MARBLE_TEST_DEVFS_H
#include <sys/types.h>
#define DEVFS_CHAR 1
#ifdef __cplusplus
extern "C" {
#endif
void *devfs_make_node(dev_t dev, int type, uid_t uid, gid_t gid, int flags, const char *name);
#ifdef __cplusplus
}
#endif
#endif
