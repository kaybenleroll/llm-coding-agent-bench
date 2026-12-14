/*
 * agent-forwarder: the first process (PID 1) of an agent container.
 *
 *     agent-forwarder PORT SOCKET -- COMMAND [ARG...]
 *
 * The container has no network but its own loopback. This listens on
 * 127.0.0.1:PORT and passes each connection on to the unix socket SOCKET, where
 * the relay on the host answers. It listens before COMMAND starts, so COMMAND
 * never finds the port closed.
 *
 * It also reaps every process that is left to it, passes SIGHUP, SIGINT and
 * SIGTERM on to COMMAND, and ends with the exit status of COMMAND (128+N if a
 * signal killed it), which ends the container.
 *
 * Exit status for its own errors: 125, or 127 if COMMAND cannot be run.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

#define EXIT_FORWARDER 125
#define EXIT_NOT_STARTED 127

static void fail(const char *what)
{
    fprintf(stderr, "agent-forwarder: %s: %s\n", what, strerror(errno));
    exit(EXIT_FORWARDER);
}

/* Copy both ways until both sides have closed, or one breaks. */
static void pump(int client, int relay)
{
    struct pollfd side[2] = { { client, POLLIN, 0 }, { relay, POLLIN, 0 } };
    static char buffer[65536];
    int open = 2;

    while (open > 0) {
        if (poll(side, 2, -1) < 0) {
            if (errno == EINTR)
                continue;
            return;
        }
        for (int i = 0; i < 2; i++) {
            if (side[i].fd < 0 || side[i].revents == 0)
                continue;
            int from = i ? relay : client, to = i ? client : relay;
            ssize_t n = read(from, buffer, sizeof buffer);
            if (n < 0)
                return;                 /* reset: drop both sides */
            if (n == 0) {
                shutdown(to, SHUT_WR);
                side[i].fd = -1;
                open--;
                continue;
            }
            for (ssize_t done = 0, written; done < n; done += written)
                if ((written = write(to, buffer + done, (size_t)(n - done))) <= 0)
                    return;
        }
    }
}

int main(int argc, char **argv)
{
    if (argc < 5 || strcmp(argv[3], "--") != 0) {
        fprintf(stderr, "usage: agent-forwarder PORT SOCKET -- COMMAND [ARG...]\n");
        return EXIT_FORWARDER;
    }
    char *end = NULL;
    long port = strtol(argv[1], &end, 10);
    struct sockaddr_un relay_at = { .sun_family = AF_UNIX };
    if (*argv[1] == '\0' || *end != '\0' || port < 1 || port > 65535
        || strlen(argv[2]) >= sizeof relay_at.sun_path) {
        fprintf(stderr, "agent-forwarder: bad port or socket path\n");
        return EXIT_FORWARDER;
    }
    strcpy(relay_at.sun_path, argv[2]);

    int listener = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0), one = 1;
    if (listener < 0)
        fail("socket");
    setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    struct sockaddr_in at = { .sin_family = AF_INET, .sin_port = htons((unsigned short)port) };
    at.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (bind(listener, (struct sockaddr *)&at, sizeof at) != 0 || listen(listener, 16) != 0)
        fail("listen");

    sigset_t waited, before;
    sigemptyset(&waited);
    sigaddset(&waited, SIGCHLD);
    sigaddset(&waited, SIGHUP);
    sigaddset(&waited, SIGINT);
    sigaddset(&waited, SIGTERM);
    if (sigprocmask(SIG_BLOCK, &waited, &before) != 0)
        fail("sigprocmask");
    int signals = signalfd(-1, &waited, SFD_CLOEXEC);
    if (signals < 0)
        fail("signalfd");

    pid_t command = fork();
    if (command < 0)
        fail("fork");
    if (command == 0) {
        sigprocmask(SIG_SETMASK, &before, NULL);
        execvp(argv[4], argv + 4);
        fprintf(stderr, "agent-forwarder: cannot run %s: %s\n", argv[4], strerror(errno));
        _exit(EXIT_NOT_STARTED);
    }
    /* Only here, after the fork: an ignored signal stays ignored across an exec. */
    signal(SIGPIPE, SIG_IGN);

    struct pollfd waiting[2] = { { signals, POLLIN, 0 }, { listener, POLLIN, 0 } };
    for (;;) {
        if (poll(waiting, 2, -1) < 0) {
            if (errno == EINTR)
                continue;
            fail("poll");
        }
        if (waiting[0].revents != 0) {
            struct signalfd_siginfo got;
            if (read(signals, &got, sizeof got) != sizeof got)
                fail("read signalfd");
            if (got.ssi_signo != SIGCHLD)
                kill(command, (int)got.ssi_signo);
            int status;
            pid_t pid;
            while ((pid = waitpid(-1, &status, WNOHANG)) > 0)
                if (pid == command)
                    return WIFSIGNALED(status) ? 128 + WTERMSIG(status) : WEXITSTATUS(status);
        }
        if (waiting[1].revents != 0) {
            int client = accept4(listener, NULL, NULL, SOCK_CLOEXEC);
            if (client < 0)
                continue;
            pid_t child = fork();
            if (child == 0) {
                close(listener);
                close(signals);
                sigprocmask(SIG_SETMASK, &before, NULL);
                int relay = socket(AF_UNIX, SOCK_STREAM, 0);
                if (relay < 0 || connect(relay, (struct sockaddr *)&relay_at, sizeof relay_at) != 0) {
                    perror("agent-forwarder: connect to the relay");
                    _exit(EXIT_FORWARDER);
                }
                pump(client, relay);
                _exit(0);
            }
            if (child < 0)
                perror("agent-forwarder: fork");
            close(client);
        }
    }
}
