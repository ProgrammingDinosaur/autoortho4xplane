/* Small OS boundary for the X-Plane plugin. Only the I/O helper opens
   files or waits for work. The simulator only tries the lock and wakes it. */
#pragma once
#include <stdint.h>
#include <stdatomic.h>
#include <stdio.h>
#include <string.h>

#ifdef _WIN32
#include <winsock2.h>
#include <windows.h>
#include <wchar.h>

static inline uint64_t host_ms(void) { return GetTickCount64(); }
static inline int64_t host_counter(void) {
    LARGE_INTEGER v;
    QueryPerformanceCounter(&v);
    return v.QuadPart;
}
static inline int64_t host_frequency(void) {
    LARGE_INTEGER v;
    QueryPerformanceFrequency(&v);
    return v.QuadPart;
}

typedef SOCKET HostSocket;
typedef int HostAddressSize;
#define HOST_INVALID INVALID_SOCKET
static inline int host_network(void) {
    WSADATA info;
    return WSAStartup(MAKEWORD(2,2), &info) == 0;
}
static inline void host_cleanup(void) { WSACleanup(); }
static inline void host_close(HostSocket s) { closesocket(s); }
static inline int host_nonblocking(HostSocket s) {
    u_long enable = 1;
    return ioctlsocket(s, FIONBIO, &enable) == 0;
}

typedef DWORD HostThreadId;
static inline HostThreadId host_self(void) { return GetCurrentThreadId(); }
static inline int host_current(HostThreadId id) { return host_self() == id; }

typedef SRWLOCK HostLock;
#define HOST_LOCK_INIT SRWLOCK_INIT
#define host_lock AcquireSRWLockExclusive
#define host_try_lock TryAcquireSRWLockExclusive
#define host_unlock ReleaseSRWLockExclusive
#define host_try_read TryAcquireSRWLockShared
#define host_end_read ReleaseSRWLockShared

typedef struct { HANDLE thread, stop, work; } HostWorker;
#define HOST_ENTRY DWORD WINAPI
static inline int host_start(HostWorker *w, LPTHREAD_START_ROUTINE run) {
    w->stop = CreateEventW(NULL, TRUE, FALSE, NULL);
    w->work = CreateEventW(NULL, FALSE, FALSE, NULL);
    if (w->stop && w->work) {
        w->thread = CreateThread(NULL, 0, run, NULL, 0, NULL);
        if (w->thread) return 1;
    }
    if (w->stop) CloseHandle(w->stop);
    if (w->work) CloseHandle(w->work);
    return 0;
}
static inline void host_wake(HostWorker *w) { SetEvent(w->work); }
static inline int host_wait(HostWorker *w, int ms) {
    HANDLE events[] = {w->stop, w->work};
    DWORD result = WaitForMultipleObjects(2, events, FALSE, ms);
    return result == WAIT_TIMEOUT || result == WAIT_OBJECT_0+1;
}
static inline void host_stop(HostWorker *w) {
    SetEvent(w->stop);
    CancelSynchronousIo(w->thread);
    WaitForSingleObject(w->thread, INFINITE);
    CloseHandle(w->thread);
    CloseHandle(w->stop);
    CloseHandle(w->work);
}

static inline int host_alive(uint32_t pid) {
    HANDLE p = OpenProcess(SYNCHRONIZE, FALSE, pid);
    if (!p) return 0;
    int alive = WaitForSingleObject(p, 0) == WAIT_TIMEOUT;
    CloseHandle(p);
    return alive;
}

typedef wchar_t HostDirectory[4096];
static inline int host_directory(HostDirectory dir, const char *root) {
    if (MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, root, -1, dir, 4000) <= 1) return 0;
    wcscat(dir, L"Output/AutoOrthoPhoto/");
    return 1;
}
static inline size_t host_read(const HostDirectory dir, const char *name, void *buffer, size_t capacity) {
    wchar_t path[4200];
    swprintf(path, 4200, L"%ls%hs", dir, name);
    HANDLE f = CreateFileW(path, GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, NULL, OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, NULL);
    if (f == INVALID_HANDLE_VALUE) return 0;
    LARGE_INTEGER bytes;
    DWORD n = 0;
    if (!GetFileSizeEx(f, &bytes) || bytes.QuadPart <= 0 || (uint64_t)bytes.QuadPart > capacity ||
        !ReadFile(f, buffer, (DWORD)bytes.QuadPart, &n, NULL) || n != bytes.QuadPart)
        n = 0;
    CloseHandle(f);
    return n;
}
static inline int host_replace(const HostDirectory dir, const void *data, size_t size) {
    wchar_t tmp[4200], target[4200];
    swprintf(tmp, 4200, L"%lsstate-%lu-%llu.tmp", dir, GetCurrentProcessId(), GetTickCount64());
    swprintf(target, 4200, L"%lsstate.bin", dir);
    HANDLE f = CreateFileW(tmp, GENERIC_WRITE, 0, NULL, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, NULL);
    if (f == INVALID_HANDLE_VALUE) return 0;
    DWORD n;
    int ok = WriteFile(f, data, (DWORD)size, &n, NULL) && n == size;
    CloseHandle(f);
    if (ok && MoveFileExW(tmp, target, MOVEFILE_REPLACE_EXISTING)) return 1;
    DeleteFileW(tmp);
    return 0;
}

typedef HANDLE HostSignal;
#define HOST_SIGNAL_INIT NULL
static inline void host_clear(HostSignal *s) {
    if (*s) CloseHandle(*s);
    *s = NULL;
}
static inline void host_signal(HostSignal *s, const HostDirectory dir, const char *token, int starting) {
    (void)dir;
    if (!*s) {
        char name[80];
        snprintf(name, sizeof(name), "Local\\AutoOrthoPhoto-%s", token);
        *s = CreateEventA(NULL, TRUE, FALSE, name);
    }
    if (*s) {
        if (starting) SetEvent(*s);
        else ResetEvent(*s);
    }
}
#else
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

static inline int64_t host_frequency(void) { return 1000000000; }
static inline int64_t host_counter(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec*host_frequency() + t.tv_nsec;
}
static inline uint64_t host_ms(void) { return (uint64_t)host_counter()/1000000; }

typedef int HostSocket;
typedef socklen_t HostAddressSize;
#define HOST_INVALID (-1)
static inline int host_network(void) { return 1; }
static inline void host_cleanup(void) {}
static inline void host_close(HostSocket s) { close(s); }
static inline int host_nonblocking(int fd) {
    return fcntl(fd, F_SETFD, FD_CLOEXEC) == 0 && fcntl(fd, F_SETFL, O_NONBLOCK) == 0;
}

typedef pthread_t HostThreadId;
static inline HostThreadId host_self(void) { return pthread_self(); }
static inline int host_current(HostThreadId id) { return pthread_equal(host_self(), id); }

typedef pthread_mutex_t HostLock;
#define HOST_LOCK_INIT PTHREAD_MUTEX_INITIALIZER
#define host_lock pthread_mutex_lock
#define host_unlock pthread_mutex_unlock
static inline int host_try_lock(HostLock *lock) { return pthread_mutex_trylock(lock) == 0; }
#define host_try_read host_try_lock
#define host_end_read host_unlock

/* A full pipe already promises a wake. No condition-variable mutex or
   blocking write on the simulator thread, even when the disk is behind. */
typedef struct { pthread_t thread; int wake[2]; atomic_int stop; } HostWorker;
#define HOST_ENTRY void *
static inline int host_start(HostWorker *w, void *(*run)(void *)) {
    atomic_store(&w->stop, 0);
    if (pipe(w->wake)) return 0;
    if (host_nonblocking(w->wake[0]) && host_nonblocking(w->wake[1]) &&
        !pthread_create(&w->thread, NULL, run, NULL)) return 1;
    close(w->wake[0]);
    close(w->wake[1]);
    return 0;
}
static inline void host_wake(HostWorker *w) {
    ssize_t n = write(w->wake[1], "!", 1);
    (void)n;
}
static inline int host_wait(HostWorker *w, int ms) {
    struct pollfd p = {w->wake[0], POLLIN, 0};
    if (poll(&p, 1, ms) > 0) {
        char work[256];
        ssize_t n = read(p.fd, work, sizeof(work));
        (void)n;
    }
    return !atomic_load(&w->stop);
}
static inline void host_stop(HostWorker *w) {
    atomic_store(&w->stop, 1);
    host_wake(w);
    pthread_join(w->thread, NULL);
    close(w->wake[0]);
    close(w->wake[1]);
}

static inline int host_alive(uint32_t pid) {
    return pid && pid <= INT32_MAX && (kill((pid_t)pid, 0) == 0 || errno == EPERM);
}

typedef char HostDirectory[4096];
static inline int host_directory(HostDirectory dir, const char *root) {
    if (!*root || strlen(root) >= 4000) return 0;
    strcpy(dir, root);
    strcat(dir, "Output/AutoOrthoPhoto/");
    return 1;
}
static inline size_t host_read(const HostDirectory dir, const char *name, void *buffer, size_t capacity) {
    char path[4200];
    snprintf(path, sizeof(path), "%s%s", dir, name);
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) return 0;
    struct stat st;
    size_t n = 0;
    if (!fstat(fd, &st) && S_ISREG(st.st_mode) && st.st_size > 0 &&
        (uint64_t)st.st_size <= capacity && read(fd, buffer, st.st_size) == st.st_size)
        n = (size_t)st.st_size;
    close(fd);
    return n;
}
static inline int host_replace(const HostDirectory dir, const void *data, size_t size) {
    char tmp[4200], target[4200];
    snprintf(tmp, sizeof(tmp), "%sstate-%d-%llu.tmp", dir, (int)getpid(), (unsigned long long)host_ms());
    snprintf(target, sizeof(target), "%sstate.bin", dir);
    int fd = open(tmp, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    if (fd < 0) return 0;
    int ok = write(fd, data, size) == (ssize_t)size;
    if (!close(fd) && ok && !rename(tmp, target)) return 1;
    unlink(tmp);
    return 0;
}

/* Each endpoint has a fresh random token. Never adopt an existing file
   (it may be stale after a crash), or remove another owner's replacement. */
typedef struct { int fd; char path[4200]; } HostSignal;
#define HOST_SIGNAL_INIT {.fd = -1}
static inline void host_clear(HostSignal *s) {
    if (s->fd < 0) return;
    struct stat ours, current;
    if (!fstat(s->fd, &ours) && !lstat(s->path, &current) &&
        ours.st_dev == current.st_dev && ours.st_ino == current.st_ino)
        unlink(s->path);
    close(s->fd);
    s->fd = -1;
}
static inline void host_signal(HostSignal *s, const HostDirectory dir, const char *token, int starting) {
    if (s->fd < 0) {
        snprintf(s->path, sizeof(s->path), "%sstart-%s.lock", dir, token);
        s->fd = open(s->path, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
        if (s->fd < 0) return;
        if (flock(s->fd, LOCK_EX | LOCK_NB)) {
            host_clear(s);
            return;
        }
    }
    if (pwrite(s->fd, starting ? "S" : "L", 1, 0) != 1) host_clear(s);
}
#endif
