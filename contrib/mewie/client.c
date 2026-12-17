/* The empty group's only capability is connecting to this one socket. */
#define _GNU_SOURCE
#include <fcntl.h>
#include <grp.h>
#include <pwd.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

#define BASE "/usr/local/libexec/fulcrum-mewie/"
int main(int argc, char **argv) {
    char path[4096] = {0};
    for (int i = 0; i < 3; i++) {
        if (fcntl(i, F_GETFD) < 0) return 2;
    }
    struct passwd *user = getpwnam("musegadget");
    if (!user || getuid() != user->pw_uid || geteuid() != getuid()) return 1;
    struct group *group = getgrnam("fulcrum-mewie");
    if (!group || getegid() != group->gr_gid || getgid() == getegid()) return 1;
    if (readlink("/proc/self/exe", path, sizeof(path)-1) <= 0 ||
        strcmp(path, BASE "client") != 0) return 1;
    struct sockaddr_un addr = {.sun_family=AF_UNIX, .sun_path="/run/fulcrum/mewie.sock"};
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return 1;
    if (fd < 3) {
        close(fd);
        return 2;
    }
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr))) return 1;
    if (setresgid(getgid(), getgid(), getgid())) return 1;
    if (fd != 3) {
        if (dup2(fd, 3) < 0) return 1;
        close(fd);
    }
    if (close_range(4, ~0U, 0) || argc < 2 || argc > 8) return 1;
    char *args[12] = {"/usr/bin/python3", "-I", BASE "client.py"};
    for (int i=1; i<argc; i++) args[2+i] = argv[i];
    char *env[] = {"PATH=/usr/bin:/bin", NULL};
    execve(args[0], args, env);
    return 1;
}
