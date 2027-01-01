#ifndef MARBLE_TEST_SYS_UIO_H
#define MARBLE_TEST_SYS_UIO_H
#ifdef __cplusplus
extern "C" {
#endif
struct uio { const char *data; int offset; int resid; };
#define uio_resid(uio) ((uio)->resid)
int uiomove(char *buffer, int bytes, struct uio *uio);
#ifdef __cplusplus
}
#endif
#endif
