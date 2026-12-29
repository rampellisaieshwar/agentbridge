/* AgentBridge.app: the app macOS sees behind the bridged sessions.

   macOS decides per app who may reach the local network, or open Downloads. A tmux server that
   launchd starts belongs to no app: macOS then refuses the local network without ever asking
   ("No route to host"). This program starts the server instead and stays until the server ends,
   so what runs in the sessions counts as AgentBridge, and macOS can ask about it by name.

   AgentBridge <launchd job> <tmux> <tmux arguments that start the first session...>
   Build: agentbridge/mac/build.sh */
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/event.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;

static int run(char *const argv[], int out) {
    posix_spawn_file_actions_t files;
    pid_t pid;
    int status;
    posix_spawn_file_actions_init(&files);
    if (out >= 0) posix_spawn_file_actions_adddup2(&files, out, 1);
    if (posix_spawn(&pid, argv[0], &files, NULL, argv, environ)) return -1;
    if (waitpid(pid, &status, 0) < 0) return -1;
    return WIFEXITED(status) ? WEXITSTATUS(status) : -1;
}

static pid_t server(char *tmux) {
    char *ask[] = {tmux, "display-message", "-p", "#{pid}", NULL}, text[32] = "";
    int ends[2];
    if (pipe(ends)) return 0;
    int failed = run(ask, ends[1]);
    close(ends[1]);
    ssize_t size = failed ? 0 : read(ends[0], text, sizeof text - 1);
    close(ends[0]);
    return size > 0 ? (pid_t)atoi(text) : 0;
}

int main(int argc, char **argv) {
    if (argc < 4) {
        fprintf(stderr, "AgentBridge starts this for its sessions; run `agb` instead.\n");
        return 2;
    }
    int failed = run(argv + 2, -1);
    pid_t pid = failed ? 0 : server(argv[2]);
    if (pid > 1) {
        struct kevent wait_for, event;
        int queue = kqueue();
        EV_SET(&wait_for, pid, EVFILT_PROC, EV_ADD | EV_ONESHOT, NOTE_EXIT, 0, NULL);
        if (queue >= 0) kevent(queue, &wait_for, 1, &event, 1, NULL); /* error: it has ended already */
    }
    char job[256]; /* the launchd job is done: take it off the list */
    snprintf(job, sizeof job, "gui/%u/%s", getuid(), argv[1]);
    execl("/bin/launchctl", "launchctl", "bootout", job, (char *)NULL);
    return failed ? 1 : 0;
}
