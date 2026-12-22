/* Header-free shim: hosts may lack libc headers; only glibc symbols are used.
 *
 * Node names the main thread "MainThread" (shown as the process name by
 * system monitors reading /proc/<pid>/comm). The supervisor preloads this
 * library with AGENTS_AGENT set so Copilot CLI processes advertise their
 * agent instead. Every other process is left untouched, and the comm name
 * is truncated to the kernel's 15-byte limit.
 */
typedef unsigned long size_t;
typedef long ssize_t;
typedef unsigned long pthread_t;

extern char *getenv(const char *);
extern int snprintf(char *, size_t, const char *, ...);
extern ssize_t readlink(const char *, char *, size_t);
extern char *strrchr(const char *, int);
extern char *strstr(const char *, const char *);
extern int strcmp(const char *, const char *);
extern void *dlsym(void *, const char *);
extern pthread_t pthread_self(void);
extern char *program_invocation_name;
extern int open(const char *, int, ...);
extern ssize_t read(int, void *, size_t);
extern int close(int);

#define RTLD_NEXT ((void *)-1)
#define PATH_MAX 4096
#define COMM_MAX 15
#define TITLE_PREFIX "Agent "

static int (*real_setname)(pthread_t, const char *);
static int process_is_copilot;

static int basename_is(const char *path, const char *want) {
    const char *base;
    if (!path) return 0;
    base = strrchr(path, '/');
    base = base ? base + 1 : path;
    return strcmp(base, want) == 0;
}

static int exe_is(const char *want) {
    char path[PATH_MAX];
    ssize_t n = readlink("/proc/self/exe", path, sizeof(path) - 1);
    if (n <= 0) return 0;
    path[n] = '\0';
    return basename_is(path, want);
}

/* The npm launcher runs as `node /.../node_modules/.bin/copilot ...`; the
 * native child's argv[1] is a CLI option, so only a second argv that names
 * copilot or its npm loader identifies the launcher. */
static int cmdline_is_launcher(void) {
    char buf[PATH_MAX * 2];
    int fd = open("/proc/self/cmdline", 0);
    ssize_t n, i;
    if (fd < 0) return 0;
    n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0) return 0;
    buf[n] = '\0';
    for (i = 0; i < n; i++) {
        if (buf[i] == '\0') break;
    }
    if (i + 1 >= n) return 0;
    return basename_is(buf + i + 1, "copilot") || strstr(buf + i + 1, "npm-loader.js") != 0;
}

static void agent_title(char *out, size_t size) {
    const char *agent = getenv("AGENTS_AGENT");
    if (!agent || !*agent) { out[0] = '\0'; return; }
    snprintf(out, size, TITLE_PREFIX "%s", agent);
}

static void raw_setname(const char *name) {
    if (!real_setname) real_setname = (int (*)(pthread_t, const char *))dlsym(RTLD_NEXT, "pthread_setname_np");
    if (real_setname) real_setname(pthread_self(), name);
}

__attribute__((constructor))
static void title_constructor(void) {
    char title[COMM_MAX + 1];
    process_is_copilot = exe_is("copilot") || basename_is(program_invocation_name, "copilot") || cmdline_is_launcher();
    if (!process_is_copilot) return;
    agent_title(title, sizeof(title));
    if (title[0]) raw_setname(title);
}

int pthread_setname_np(pthread_t thread, const char *name) {
    char title[COMM_MAX + 1];
    if (!real_setname) real_setname = (int (*)(pthread_t, const char *))dlsym(RTLD_NEXT, "pthread_setname_np");
    if (process_is_copilot && name && strcmp(name, "MainThread") == 0 && thread == pthread_self()) {
        agent_title(title, sizeof(title));
        if (title[0]) name = title;
    }
    return real_setname(thread, name);
}
