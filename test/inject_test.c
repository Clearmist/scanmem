/*
    Test the functions of inject.c on a program with several threads.

    Usage: inject_test [ROUNDS] [PROGRAM]

    PROGRAM is this test for another architecture, which is used as the target.

    This library is free software: you can redistribute it and/or modify
    it under the terms of the GNU Lesser General Public License as published
    by the Free Software Foundation; either version 3 of the License, or
    (at your option) any later version.

    This library is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU Lesser General Public License for more details.

    You should have received a copy of the GNU Lesser General Public License
    along with this library.  If not, see <http://www.gnu.org/licenses/>.
*/

#define _GNU_SOURCE
#include <errno.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include "inject.h"

#define CHECK(condition) do { \
    if (!(condition)) { \
        fprintf(stderr, "%s:%d: failed: %s\n", __FILE__, __LINE__, #condition); \
        if (child > 0) kill(child, SIGKILL); \
        exit(1); \
    } } while (0)

#if defined(__x86_64__) || defined(__i386__)

/* 5 bytes that get replaced by a jump, and a return */
__asm__(".text\n.p2align 4\nvictim: movl $1, %eax\nret\n.p2align 4\n");
extern int victim(void);

/* What the target tells the test. The addresses are for the test to use. */
typedef struct {
    uint64_t victim;
    uint64_t status;
} info_t;

/* It is read through /proc/<pid>/mem. */
typedef struct {
    volatile uint32_t old_calls, new_calls, bad_calls, interrupted, traps, wakeups;
} status_t;

static status_t status;
static int pipe_fds[2];
static pthread_mutex_t mutex = PTHREAD_MUTEX_INITIALIZER;

static void on_trap(int sig)
{
    status.traps++;
}

static void *call_thread(void *arg)
{
    for (;;) {
        for (int i = 0; i < 1000; i++) {
            int n = victim();
            if (n == 1) status.old_calls++;
            else if (n == 2) status.new_calls++;
            else status.bad_calls++;
        }
    }
    return NULL;
}

static void *read_thread(void *arg)
{
    char c;
    if (read(pipe_fds[0], &c, 1) != 1)
        status.interrupted++;
    pause();
    return NULL;
}

static void *poll_thread(void *arg)
{
    struct pollfd fd = { .fd = pipe_fds[0], .events = POLLPRI };
    if (poll(&fd, 1, -1) != 0)
        status.interrupted++;
    return NULL;
}

/* this one is continued by a different way than others */
static void *sleep_thread(void *arg)
{
    for (;;) {
        struct timespec start, end, delay = { 0, 20000000 };
        clock_gettime(CLOCK_MONOTONIC, &start);
        if (nanosleep(&delay, NULL) != 0)
            status.interrupted++;
        clock_gettime(CLOCK_MONOTONIC, &end);
        if ((end.tv_sec - start.tv_sec) * 1000000000LL + end.tv_nsec - start.tv_nsec < delay.tv_nsec)
            status.interrupted++;
        status.wakeups++;
    }
    return NULL;
}

static void *lock_thread(void *arg)
{
    pthread_mutex_lock(&mutex);
    status.interrupted++;
    return NULL;
}

static void *exit_thread(void *arg)
{
    return NULL;
}

static void *spawn_thread(void *arg)
{
    for (;;) {
        pthread_t t;
        if (pthread_create(&t, NULL, exit_thread, NULL) == 0)
            pthread_join(t, NULL);
        usleep(100);
    }
    return NULL;
}

/* Do what Wine does: reserve everything that a jump can reach */
static void reserve_all(void)
{
    const uint64_t near = (uintptr_t)&victim;
    /* 32-bit code can reach all addresses */
    const uint64_t last = sizeof(void *) == 4 ? 0xf0000000 : (near + 0x90000000) & ~0xffffULL;
    uint64_t gap = sizeof(void *) == 4 ? 0x10000 : (near - 0x90000000) & ~0xffffULL;
    char line[512];
    FILE *f = fopen("/proc/self/maps", "r");

    while (f && gap < last && fgets(line, sizeof(line), f)) {
        unsigned long start, end;
        if (sscanf(line, "%lx-%lx", &start, &end) != 2)
            continue;
        if (start > last)
            start = last;
        if (start > gap)
            mmap((void *)(uintptr_t)gap, start - gap, PROT_NONE,
                 MAP_PRIVATE | MAP_ANONYMOUS | MAP_NORESERVE | MAP_FIXED, -1, 0);
        if (end > gap)
            gap = end;
    }
    if (f)
        fclose(f);
}

static int run_target(bool reserved)
{
    void *(*const functions[])(void *) = { call_thread, read_thread, poll_thread, sleep_thread,
                                           lock_thread, spawn_thread };
    info_t info = { (uintptr_t)&victim, (uintptr_t)&status };
    struct sigaction action = { .sa_handler = on_trap };

    sigaction(SIGTRAP, &action, NULL);
    pthread_mutex_lock(&mutex);
    if (pipe(pipe_fds) != 0)
        return 1;
    for (size_t i = 0; i < sizeof(functions) / sizeof(functions[0]); i++) {
        pthread_t t;
        if (pthread_create(&t, NULL, functions[i], NULL) != 0)
            return 1;
    }
    if (reserved)
        reserve_all();
    if (write(STDOUT_FILENO, &info, sizeof(info)) != sizeof(info))
        return 1;
    for (;;)
        pause();
}

static pid_t child;

static void read_target(uint64_t address, void *data, size_t size)
{
    char path[64];
    FILE *f;

    snprintf(path, sizeof(path), "/proc/%d/mem", child);
    CHECK((f = fopen(path, "rb")) != NULL);
    CHECK(fseeko(f, address, SEEK_SET) == 0);
    CHECK(fread(data, 1, size, f) == size);
    fclose(f);
}

static status_t read_status(const info_t *info)
{
    status_t s;
    read_target(info->status, &s, sizeof(s));
    return s;
}

/* wait until the changed code was used, the target may have few CPU cores */
static void wait_for_calls(const info_t *info, bool want_new)
{
    status_t start = read_status(info), now;
    for (int i = 0; i < 5000; i++) {
        now = read_status(info);
        if ((want_new ? now.new_calls - start.new_calls : now.old_calls - start.old_calls) > 2000)
            return;
        usleep(1000);
    }
    CHECK(!"the code was not used");
}

/* the flags of the memory at an address, or "" */
static const char *get_flags(uint64_t address)
{
    static char flags[8];
    char path[64], line[512];
    unsigned long start, end;
    FILE *f;

    snprintf(path, sizeof(path), "/proc/%d/maps", child);
    CHECK((f = fopen(path, "r")) != NULL);
    while (fgets(line, sizeof(line), f)) {
        if (sscanf(line, "%lx-%lx %7s", &start, &end, flags) == 3 && address >= start && address < end) {
            fclose(f);
            return flags;
        }
    }
    fclose(f);
    return "";
}

static int run_test(int rounds, const char *program, bool reserved)
{
    const uint8_t new_function[] = { 0xb8, 2, 0, 0, 0, 0xc3 };
    const size_t lengths[2] = { sizeof(new_function), 5 };
    uint8_t old_code[5], code[5], data[sizeof(new_function) + 5];
    uint64_t address, victim_address;
    info_t info;
    status_t s;
    int fds[2];

    CHECK(pipe(fds) == 0);
    child = fork();
    if (child == 0) {
        dup2(fds[1], STDOUT_FILENO);
        execl(program, program, "target", reserved ? "reserved" : NULL, NULL);
        _exit(1);
    }
    close(fds[1]);
    CHECK(read(fds[0], &info, sizeof(info)) == sizeof(info));
    victim_address = info.victim;
    read_target(victim_address, old_code, sizeof(old_code));

    int ret = sm_target_alloc(child, victim_address, 0, 100, PROT_READ | PROT_WRITE | PROT_EXEC, &address);
    if (ret == SM_INJECT_UNSUPPORTED || ret == SM_INJECT_NO_ATTACH) {
        fprintf(stderr, "skipped: ptrace does not work here (%d)\n", ret);
        kill(child, SIGKILL);
        return 77;
    }
    CHECK(ret == SM_INJECT_OK);
    CHECK(sm_target_free(child, address, 100) == SM_INJECT_OK);
    CHECK(strcmp(get_flags(address), reserved ? "---p" : "") == 0);

    for (int i = 0; i < rounds; i++) {
        address = 0;
        CHECK(sm_target_alloc(child, victim_address, 0, 5000, PROT_READ | PROT_WRITE | PROT_EXEC, &address) == 0);
        /* 32-bit code can reach all addresses */
        CHECK(address != 0 && (victim_address < 1ULL << 32 || llabs((long long)(address - victim_address)) < 0x7fffffffLL));
        read_target(address + 4999, code, 1);

        const int32_t distance = (int32_t)(address - (victim_address + 5));
        const uint64_t addresses[2] = { address, victim_address };
        memcpy(data, new_function, sizeof(new_function));
        data[sizeof(new_function)] = 0xe9;
        memcpy(data + sizeof(new_function) + 1, &distance, 4);
        CHECK(sm_target_patch(child, 2, addresses, lengths, data) == 0);
        if (i % 10 == 0)
            wait_for_calls(&info, true);

        CHECK(sm_target_patch(child, 1, &victim_address, lengths + 1, old_code) == 0);
        read_target(victim_address, code, sizeof(code));
        CHECK(memcmp(code, old_code, sizeof(code)) == 0);
        CHECK(sm_target_free(child, address, 5000) == 0);
        if (i % 10 == 0)
            wait_for_calls(&info, false);
        s = read_status(&info);
        CHECK(s.bad_calls == 0 && s.interrupted == 0 && s.traps == 0);
    }

    /* a limit without a near address */
    CHECK(sm_target_alloc(child, 0, 1ULL << 32, 4096, PROT_READ, &address) == 0);
    CHECK(address != 0 && address + 4096 <= 1ULL << 32);
    CHECK(sm_target_protect(child, address + 10, 100, PROT_READ | PROT_WRITE) == 0);
    CHECK(strcmp(get_flags(address), "rw-p") == 0);
    /* if one block fails, then the others stay as they were */
    {
        const uint64_t addresses[2] = { victim_address, 8 };
        CHECK(sm_target_patch(child, 2, addresses, lengths, data) == SM_INJECT_NO_ACCESS);
        read_target(victim_address, code, sizeof(code));
        CHECK(memcmp(code, old_code, sizeof(code)) == 0);
    }

    s = read_status(&info);
    CHECK(s.interrupted == 0);

    /* The handler for SIGTRAP must still be there. The signal can interrupt any thread. */
    kill(child, SIGTRAP);
    usleep(300000);
    s = read_status(&info);
    CHECK(s.traps == 1 && s.wakeups > 0);
    CHECK(waitpid(child, NULL, WNOHANG) == 0);
    kill(child, SIGKILL);
    waitpid(child, NULL, 0);
    close(fds[0]);
    return 0;
}

int main(int argc, char **argv)
{
    const int rounds = argc > 1 ? atoi(argv[1]) : 50;
    const char *program = argc > 2 ? argv[2] : "/proc/self/exe";
    int ret;

    if (argc > 1 && strcmp(argv[1], "target") == 0)
        return run_target(argc > 2);
    ret = run_test(rounds, program, false);
    return ret ? ret : run_test(rounds, program, true);
}

#else

int main(void)
{
    return 77;
}

#endif
