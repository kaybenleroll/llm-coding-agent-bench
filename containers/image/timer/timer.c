/*
 * sandbox-timer: the first process (PID 1) of a sandbox container.
 *
 *     sandbox-timer --stop-s SECONDS -- COMMAND [ARG...]
 *
 * It runs COMMAND, times it with the monotonic clock, stops it at the stop time,
 * and writes one record to file descriptor 3, which the host passes in. Only the
 * program is timed: the clock starts just before COMMAND is started, and stops
 * when no process that came from it is left.
 *
 * The program runs as the same user and must not be able to forge the record:
 *  - the timer is not dumpable, so the program cannot trace it, read its memory
 *    or open its files through /proc;
 *  - descriptor 3 is close-on-exec and is also closed before the exec;
 *  - the kernel drops SIGKILL, SIGSTOP and every signal left at its default
 *    that a process in the container sends to PID 1, and no handler is set.
 * The program can still make the timer end without a good record (for example
 * with SIGTERM, or by lowering the timer's resource limits). That only fails the
 * attempt: no record, or any record but "exited" with status 0, is not a pass.
 *
 * The record is one line:
 *     {"v":1,"state":S,"code":C,"signal":N,"time_ns":T,"stop_ns":L}
 * S is "exited" (status C), "signaled" (killed by signal N), "stopped" (the stop
 * time was reached), "interrupted" (the timer got signal N and gave up) or
 * "not-started" (COMMAND could not be run).
 *
 * Exit status: that of COMMAND, 128+N if a signal killed it or interrupted the
 * timer, 124 if it was stopped, 127 if it was not started, 125 on a timer error.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define RESULT_FD 3
#define EXIT_STOPPED 124
#define EXIT_TIMER 125
#define EXIT_NOT_STARTED 127
#define NS_PER_S 1000000000LL
#define MAX_STOP_S 1000000.0
#define REAP_AT_ONCE 256

static void fail(const char *what)
{
    fprintf(stderr, "sandbox-timer: %s: %s\n", what, strerror(errno));
    exit(EXIT_TIMER);
}

static void refuse(const char *why)
{
    fprintf(stderr, "sandbox-timer: %s\n", why);
    exit(EXIT_TIMER);
}

static long long now_ns(void)
{
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t) != 0)
        fail("clock_gettime");
    return (long long)t.tv_sec * NS_PER_S + t.tv_nsec;
}

static long long parse_stop(const char *text)
{
    char *end = NULL;
    errno = 0;
    double seconds = strtod(text, &end);
    if (errno != 0 || end == text || *end != '\0' || !(seconds > 0.0) || seconds > MAX_STOP_S)
        refuse("the stop time must be a number of seconds above 0");
    return (long long)(seconds * (double)NS_PER_S + 0.5);
}

/*
 * Reap children that have ended, until the program itself is among them or none
 * is waiting. Returns 1 if it gave up with more perhaps waiting: a program that
 * ends processes as fast as they are reaped must not keep the timer here.
 */
static int reap(pid_t program, int *done, int *status)
{
    for (int count = 0; count < REAP_AT_ONCE; count++) {
        int seen;
        pid_t pid = waitpid(-1, &seen, WNOHANG | __WALL);
        if (pid <= 0)
            return 0;
        if (pid == program) {
            *done = 1;
            *status = seen;
            return 0;
        }
    }
    return 1;
}

/* Kill everything else in the container and wait until it is all gone. */
static void end_all(pid_t program, int *done, int *status)
{
    for (;;) {
        /* From PID 1, -1 means every other process of this PID namespace. */
        kill(-1, SIGKILL);
        int seen;
        pid_t pid = waitpid(-1, &seen, __WALL);
        if (pid == program) {
            *done = 1;
            *status = seen;
        } else if (pid < 0) {
            if (errno == ECHILD)
                return;
            if (errno != EINTR)
                fail("waitpid");
        }
    }
}

int main(int argc, char **argv)
{
    if (argc < 5 || strcmp(argv[1], "--stop-s") != 0 || strcmp(argv[3], "--") != 0)
        refuse("usage: sandbox-timer --stop-s SECONDS -- COMMAND [ARG...]");
    long long stop_ns = parse_stop(argv[2]);
    char **command = argv + 4;

    if (getpid() != 1)
        refuse("must be the first process of the container");
    if (fcntl(RESULT_FD, F_GETFD) < 0)
        fail("descriptor 3 for the result is not open");
    if (prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0 || prctl(PR_GET_DUMPABLE, 0, 0, 0, 0) != 0)
        fail("cannot make the timer non-dumpable");
    if (fcntl(RESULT_FD, F_SETFD, FD_CLOEXEC) != 0)
        fail("cannot mark descriptor 3 close-on-exec");
    /* The program gets descriptors 0, 1 and 2 only. */
    if (syscall(SYS_close_range, (unsigned)RESULT_FD + 1, ~0U, 0) != 0)
        fail("close_range");

    /* No handlers, nothing ignored; the signals waited for below are blocked. */
    for (int number = 1; number < NSIG; number++)
        signal(number, SIG_DFL);
    sigset_t waited, none;
    sigemptyset(&none);
    sigemptyset(&waited);
    sigaddset(&waited, SIGCHLD);
    sigaddset(&waited, SIGHUP);
    sigaddset(&waited, SIGINT);
    sigaddset(&waited, SIGQUIT);
    sigaddset(&waited, SIGTERM);
    if (sigprocmask(SIG_SETMASK, &waited, NULL) != 0)
        fail("sigprocmask");

    /* Carries errno back if the exec fails; closed by a successful exec. */
    int broken[2];
    if (pipe2(broken, O_CLOEXEC | O_NONBLOCK) != 0)
        fail("pipe2");

    long long start = now_ns();
    pid_t program = fork();
    if (program < 0)
        fail("fork");
    if (program == 0) {
        close(RESULT_FD);
        close(broken[0]);
        /* A group of its own: kill(0, ...) in the program cannot reach the timer. */
        setsid();
        sigprocmask(SIG_SETMASK, &none, NULL);
        execvp(command[0], command);
        int reason = errno;
        fprintf(stderr, "sandbox-timer: cannot run %s: %s\n", command[0], strerror(reason));
        if (write(broken[1], &reason, sizeof reason) != sizeof reason)
            _exit(EXIT_TIMER);
        _exit(EXIT_NOT_STARTED);
    }
    close(broken[1]);

    int done = 0, status = 0, stopped = 0, interrupted = 0;
    for (;;) {
        int more = reap(program, &done, &status);
        if (done)
            break;
        long long left = stop_ns - (now_ns() - start);
        if (left <= 0) {
            stopped = 1;
            break;
        }
        if (more)
            left = 0;           /* only look for a signal, then go on reaping */
        struct timespec wait_for = { (time_t)(left / NS_PER_S), (long)(left % NS_PER_S) };
        int number = sigtimedwait(&waited, NULL, &wait_for);
        if (number > 0 && number != SIGCHLD) {
            interrupted = number;
            break;
        }
        if (number < 0 && errno != EAGAIN && errno != EINTR)
            fail("sigtimedwait");
    }
    /* Processes the program left behind could still be working for it, so the
     * clock is read only after they are gone. */
    end_all(program, &done, &status);
    long long elapsed = now_ns() - start;

    const char *state;
    int code = 0, number = 0, result;
    int reason;
    if (interrupted) {
        state = "interrupted";
        number = interrupted;
        result = 128 + interrupted;
    } else if (stopped || elapsed > stop_ns) {
        state = "stopped";
        result = EXIT_STOPPED;
    } else if (read(broken[0], &reason, sizeof reason) == sizeof reason) {
        state = "not-started";
        result = EXIT_NOT_STARTED;
    } else if (WIFSIGNALED(status)) {
        state = "signaled";
        number = WTERMSIG(status);
        result = 128 + number;
    } else {
        state = "exited";
        code = WEXITSTATUS(status);
        result = code;
    }

    char line[256];
    int length = snprintf(line, sizeof line,
                          "{\"v\":1,\"state\":\"%s\",\"code\":%d,\"signal\":%d,"
                          "\"time_ns\":%lld,\"stop_ns\":%lld}\n",
                          state, code, number, elapsed, stop_ns);
    if (length <= 0 || (size_t)length >= sizeof line)
        refuse("cannot format the record");
    /* One write. A cut record has no closing newline and is refused by the host. */
    ssize_t written = write(RESULT_FD, line, (size_t)length);
    if (written < 0)
        fail("cannot write the record");
    if (written != length)
        refuse("only part of the record could be written");
    return result;
}
