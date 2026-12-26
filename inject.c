/*
    Changes to the code and the memory map of the target process.

    This file is part of libscanmem.

    This library is free software: you can redistribute it and/or modify
    it under the terms of the GNU Lesser General Public License as published by
    the Free Software Foundation, either version 3 of the License, or
    (at your option) any later version.

    This library is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU Lesser General Public License for more details.

    You should have received a copy of the GNU Lesser General Public License
    along with this library.  If not, see <http://www.gnu.org/licenses/>.
*/

#ifndef _GNU_SOURCE
# define _GNU_SOURCE
#endif

#include "config.h"

#include "inject.h"

#if defined(__linux__) && defined(__x86_64__) && !defined(__ILP32__)

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/ptrace.h>
#include <sys/user.h>
#include <sys/wait.h>
#include <unistd.h>

#include "show_message.h"

#ifndef PTRACE_SEIZE
# define PTRACE_SEIZE 0x4206
#endif
#ifndef PTRACE_INTERRUPT
# define PTRACE_INTERRUPT 0x4207
#endif
#ifndef PTRACE_GETSIGMASK
# define PTRACE_GETSIGMASK 0x420a
#endif
#ifndef PTRACE_SETSIGMASK
# define PTRACE_SETSIGMASK 0x420b
#endif
#define EVENT_STOP 128              /* PTRACE_EVENT_STOP, not all libcs have it */
#define FIXED_NOREPLACE 0x100000    /* MAP_FIXED_NOREPLACE, the same */

#define CS_32BIT 0x23               /* code segment of 32-bit code */
#define SYSCALL_SIZE 2              /* both `syscall` and `int 0x80` */
#define KERNEL_SIGSET_SIZE 8

#define MAX_TRIES 200
#define RETRY_DELAY 2000            /* in microseconds */
#define GRANULARITY 0x10000UL       /* of allocations, the same as on Windows */
#define LOWEST_ADDRESS 0x10000UL
#define HIGHEST_ADDRESS 0x7fffffff0000UL
#define STACK_RESERVE (16UL << 20)  /* room for the main stack to grow */
/* What Wine reserves is much larger than this, but e.g. the heaps of glibc are smaller. */
#define MIN_RESERVED_SIZE (256UL << 20)
#define MIN_RESERVED_DISTANCE (64UL << 20)
/* A relative jump reaches 2 GiB. Leave some room, as code can be anywhere in a module. */
#define MAX_DISTANCE 0x7fff0000UL

typedef struct {
    pid_t tid;
    int signal;     /* one that was about to be delivered */
    bool in_event;  /* stopped by us, and not by a signal */
} tracee_t;

typedef struct {
    pid_t pid;
    int mem;        /* /proc/<pid>/mem */
    tracee_t *threads;
    size_t count;
    size_t capacity;
} stopped_t;

typedef struct {
    uint64_t start;
    uint64_t end;
    bool is_reserved;   /* no access and no file */
    char path[256];     /* may be cut off */
} mapping_t;

typedef struct {
    mapping_t *items;
    size_t count;
} mappings_t;


static void resume_all(stopped_t *s)
{
    for (size_t i = 0; i < s->count; i++)
        ptrace(PTRACE_DETACH, s->threads[i].tid, NULL, (void *)(long)s->threads[i].signal);
    if (s->mem >= 0)
        close(s->mem);
    free(s->threads);
    s->threads = NULL;
    s->count = s->capacity = 0;
    s->mem = -1;
}

static bool is_stopped(const stopped_t *s, pid_t tid)
{
    for (size_t i = 0; i < s->count; i++) {
        if (s->threads[i].tid == tid)
            return true;
    }
    return false;
}

static pid_t wait_for(pid_t tid, int *status)
{
    pid_t ret;
    do {
        ret = waitpid(tid, status, __WALL);
    } while (ret == -1 && errno == EINTR);
    return ret;
}

/* Returns false if the thread cannot be traced. It may also have exited, then
 * this returns true but does not add it. */
static bool stop_thread(stopped_t *s, pid_t tid)
{
    int status;

    if (s->count == s->capacity) {
        size_t capacity = s->capacity ? 2 * s->capacity : 64;
        tracee_t *threads = realloc(s->threads, capacity * sizeof(*threads));
        if (!threads)
            return false;
        s->threads = threads;
        s->capacity = capacity;
    }
    if (ptrace(PTRACE_SEIZE, tid, NULL, NULL) == -1) {
        if (errno == ESRCH)
            return true;
        /* an exiting thread also gives EPERM */
        char path[64], state = 0;
        snprintf(path, sizeof(path), "/proc/%d/task/%d/stat", s->pid, tid);
        FILE *f = fopen(path, "r");
        if (!f)
            return true;
        if (fscanf(f, "%*d (%*[^)]) %c", &state) != 1)
            state = 0;
        fclose(f);
        return state == 'Z' || state == 'X';
    }
    ptrace(PTRACE_INTERRUPT, tid, NULL, NULL);
    if (wait_for(tid, &status) == -1 || !WIFSTOPPED(status))
        return true; /* it exited */

    s->threads[s->count].tid = tid;
    s->threads[s->count].in_event = (status >> 16) == EVENT_STOP;
    s->threads[s->count].signal = (status >> 16) ? 0 : WSTOPSIG(status);
    s->count++;
    return true;
}

/* Stop all threads, including those that are started meanwhile */
static int stop_all(stopped_t *s, pid_t pid)
{
    char path[64];
    bool found_new = true;

    memset(s, 0, sizeof(*s));
    s->pid = pid;
    snprintf(path, sizeof(path), "/proc/%d/mem", pid);
    s->mem = open(path, O_RDWR | O_CLOEXEC);
    if (s->mem == -1) {
        show_error("unable to open %s: %s\n", path, strerror(errno));
        return SM_INJECT_NO_ATTACH;
    }

    snprintf(path, sizeof(path), "/proc/%d/task", pid);
    while (found_new) {
        struct dirent *entry;
        DIR *dir = opendir(path);

        found_new = false;
        if (!dir)
            break;
        while ((entry = readdir(dir)) != NULL) {
            pid_t tid = atoi(entry->d_name);
            size_t old_count = s->count;

            if (tid <= 0 || is_stopped(s, tid))
                continue;
            if (!stop_thread(s, tid)) {
                show_error("failed to attach to thread %d: %s\n", tid, strerror(errno));
                closedir(dir);
                resume_all(s);
                return SM_INJECT_NO_ATTACH;
            }
            found_new |= s->count > old_count;
        }
        closedir(dir);
    }
    if (s->count == 0) {
        resume_all(s);
        return SM_INJECT_NO_ATTACH;
    }
    return SM_INJECT_OK;
}

static bool read_mem(const stopped_t *s, uint64_t address, void *data, size_t size)
{
    size_t done = 0;
    while (done < size) {
        ssize_t n = pread(s->mem, (uint8_t *)data + done, size - done, (off_t)(address + done));
        if (n <= 0)
            return false;
        done += n;
    }
    return true;
}

static bool write_mem(const stopped_t *s, uint64_t address, const void *data, size_t size)
{
    size_t done = 0;
    while (done < size) {
        ssize_t n = pwrite(s->mem, (const uint8_t *)data + done, size - done, (off_t)(address + done));
        if (n <= 0)
            return false;
        done += n;
    }
    return true;
}

static bool read_mappings(pid_t pid, mappings_t *m)
{
    char path[64];
    char *line = NULL;
    size_t line_size = 0, capacity = 0;
    FILE *f;

    m->items = NULL;
    m->count = 0;
    snprintf(path, sizeof(path), "/proc/%d/maps", pid);
    if ((f = fopen(path, "r")) == NULL)
        return false;
    while (getline(&line, &line_size, f) != -1) {
        mapping_t item;
        char flags[8] = "";

        item.path[0] = '\0';
        if (sscanf(line, "%lx-%lx %7s %*s %*s %*s %255[^\n]", &item.start, &item.end, flags, item.path) < 3)
            continue;
        item.is_reserved = strcmp(flags, "---p") == 0 && item.path[0] == '\0';
        if (m->count == capacity) {
            capacity = capacity ? 2 * capacity : 1024;
            mapping_t *items = realloc(m->items, capacity * sizeof(*items));
            if (!items) {
                m->count = 0;
                break;
            }
            m->items = items;
        }
        m->items[m->count++] = item;
    }
    free(line);
    fclose(f);
    return m->count > 0;
}

/* Is there code of Linux at `address`? The files of Windows programs are not ELF files.
 *
 * Wine can have the kernel refuse system calls from Windows code, so the calls
 * must only be made from where it makes its own ones. */
static bool is_linux_code(const stopped_t *s, const mappings_t *m, uint64_t address)
{
    for (size_t i = 0; i < m->count; i++) {
        const mapping_t *item = &m->items[i];

        if (address < item->start || address >= item->end)
            continue;
        if (strcmp(item->path, "[vdso]") == 0)
            return true;
        if (item->path[0] != '/')
            return false;
        /* the header is in the first mapping of the file */
        for (size_t j = i + 1; j-- > 0; ) {
            char magic[4];
            if (strcmp(m->items[j].path, item->path) == 0 &&
                read_mem(s, m->items[j].start, magic, sizeof(magic)) &&
                memcmp(magic, "\177ELF", sizeof(magic)) == 0)
                return true;
        }
        return false;
    }
    return false;
}

static bool is_syscall(const uint8_t *code, bool is_32bit)
{
    if (code[0] == 0xcd && code[1] == 0x80)
        return is_32bit;
    return code[0] == 0x0f && code[1] == 0x05 && !is_32bit;
}

/* Find a system call instruction of the vDSO, which every process has. Returns 0 if there is none. */
static uint64_t find_vdso_syscall(const stopped_t *s, const mappings_t *m, bool is_32bit)
{
    for (size_t i = 0; i < m->count; i++) {
        const mapping_t *item = &m->items[i];
        size_t size = item->end - item->start;
        uint64_t found = 0;
        uint8_t *code;

        if (strcmp(item->path, "[vdso]") != 0 || (code = malloc(size)) == NULL)
            continue;
        if (read_mem(s, item->start, code, size)) {
            for (size_t j = 0; j + SYSCALL_SIZE <= size && !found; j++) {
                if (is_syscall(code + j, is_32bit))
                    found = item->start + j;
            }
        }
        free(code);
        return found;
    }
    return 0;
}

/* Find a thread that can run a system call, and the address of an instruction for it */
static const tracee_t *find_thread(const stopped_t *s, const mappings_t *m, bool allow_running,
                                   struct user_regs_struct *regs, uint64_t *instruction)
{
    for (size_t i = 0; i < s->count; i++) {
        const tracee_t *thread = &s->threads[i];
        uint8_t code[SYSCALL_SIZE];
        bool is_32bit;

        if (!thread->in_event || ptrace(PTRACE_GETREGS, thread->tid, NULL, regs) == -1)
            continue;
        is_32bit = regs->cs == CS_32BIT;
        if ((long)regs->orig_rax >= 0) {
            /* It is waiting in a system call. Use the same instruction. */
            *instruction = regs->rip - SYSCALL_SIZE;
            if (read_mem(s, *instruction, code, sizeof(code)) && is_syscall(code, is_32bit) &&
                is_linux_code(s, m, *instruction))
                return thread;
        }
        else if (allow_running && is_linux_code(s, m, regs->rip)) {
            *instruction = find_vdso_syscall(s, m, is_32bit);
            if (*instruction)
                return thread;
        }
    }
    return NULL;
}

typedef enum { CALL_MMAP, CALL_MPROTECT, CALL_MUNMAP } call_t;

/* Let a stopped thread run a system call, and then have it as it was before.
 * Returns false if that did not work. An error of the call is in `result`. */
static bool run_syscall(const tracee_t *thread, const struct user_regs_struct *old_regs, uint64_t instruction,
                        call_t call, const uint64_t args[6], int64_t *result)
{
    static const int numbers_64[] = { 9, 10, 11 }, numbers_32[] = { 192, 125, 91 }; /* mmap2 for 32 bits */
    struct user_regs_struct regs = *old_regs;
    uint64_t old_mask, mask = ~0UL;
    bool is_32bit = regs.cs == CS_32BIT;
    bool ok = false;
    int status;

    /* No signal handler may run now. SIGTRAP is ours. If it was blocked then
     * the kernel would remove its handler, and Wine needs that. */
    mask &= ~(1UL << (SIGTRAP - 1));
    if (ptrace(PTRACE_GETSIGMASK, thread->tid, (void *)KERNEL_SIGSET_SIZE, &old_mask) == -1 ||
        ptrace(PTRACE_SETSIGMASK, thread->tid, (void *)KERNEL_SIGSET_SIZE, &mask) == -1)
        return false;

    regs.rip = instruction;
    regs.orig_rax = -1; /* do not restart the interrupted system call yet */
    if (is_32bit) {
        regs.rax = numbers_32[call];
        regs.rbx = args[0];
        regs.rcx = args[1];
        regs.rdx = args[2];
        regs.rsi = args[3];
        regs.rdi = args[4];
        regs.rbp = args[5];
    }
    else {
        regs.rax = numbers_64[call];
        regs.rdi = args[0];
        regs.rsi = args[1];
        regs.rdx = args[2];
        regs.r10 = args[3];
        regs.r8 = args[4];
        regs.r9 = args[5];
    }
    if (ptrace(PTRACE_SETREGS, thread->tid, NULL, &regs) != -1 &&
        ptrace(PTRACE_SINGLESTEP, thread->tid, NULL, NULL) != -1) {
        /* An interruption by us can still be pending, then it stops before the instruction */
        for (int i = 0; i < 4; i++) {
            if (wait_for(thread->tid, &status) == -1 || !WIFSTOPPED(status))
                return false; /* the process was killed */
            if (ptrace(PTRACE_GETREGS, thread->tid, NULL, &regs) == -1)
                break;
            if (regs.rip == instruction + SYSCALL_SIZE) {
                *result = is_32bit ? (int32_t)regs.rax : (int64_t)regs.rax;
                /* addresses above 2 GiB are not errors */
                if (is_32bit && (*result < -4095 || *result >= 0))
                    *result = (uint32_t)regs.rax;
                ok = true;
                break;
            }
            if (ptrace(PTRACE_SINGLESTEP, thread->tid, NULL, NULL) == -1)
                break;
        }
    }

    /* This is a stop in the signal handling of the kernel, so when the thread
     * continues, the kernel restarts the system call that it was in. */
    if (ptrace(PTRACE_SETREGS, thread->tid, NULL, old_regs) == -1)
        ok = false;
    if (ptrace(PTRACE_SETSIGMASK, thread->tid, (void *)KERNEL_SIGSET_SIZE, &old_mask) == -1)
        ok = false;
    return ok;
}

/* Find the free addresses that are the nearest to `near`, and neither below
 * `min` nor above `max`. Returns 0 if there are none.
 *
 * This only takes what is not mapped at all. Wine maps the addresses that it
 * has reserved without access, and takes them later without asking. For those
 * see find_reserved_space(). */
static uint64_t find_space(const mappings_t *m, uint64_t near, uint64_t min, uint64_t max, size_t size)
{
    uint64_t best = 0, best_distance = UINT64_MAX;
    uint64_t gap_start = LOWEST_ADDRESS;

    for (size_t i = 0; i <= m->count; i++) {
        uint64_t gap_end = i < m->count ? m->items[i].start : HIGHEST_ADDRESS;
        uint64_t start = gap_start > min ? gap_start : min;

        if (i < m->count) {
            if (strcmp(m->items[i].path, "[stack]") == 0)
                gap_end = gap_end > STACK_RESERVE ? gap_end - STACK_RESERVE : 0;
            if (m->items[i].end > gap_start)
                gap_start = m->items[i].end;
        }
        if (gap_end > max)
            gap_end = max;
        start = (start + GRANULARITY - 1) & ~(GRANULARITY - 1);
        if (gap_end < size || start > gap_end - size)
            continue;

        uint64_t last = (gap_end - size) & ~(GRANULARITY - 1);
        if (last < start)
            continue;
        uint64_t address = near < start ? start : near > last ? last : near & ~(GRANULARITY - 1);
        uint64_t distance = address > near ? address - near : near - address;
        if (distance < best_distance) {
            best = address;
            best_distance = distance;
        }
    }
    return best;
}

/* Find a place in memory that Wine has reserved, for the case that there is no other.
 * Returns 0 if there is none.
 *
 * Some versions of Wine reserve all of the lowest 4 or 8 GiB, where many games are.
 * Wine does not know that we take some of it, and would map over it. But it hands
 * out this memory from one of the ends. So take what is the farthest away from
 * both, which is only reached if a game allocates very much. */
static uint64_t find_reserved_space(const mappings_t *m, uint64_t min, uint64_t max, size_t size)
{
    uint64_t best = 0, best_distance = MIN_RESERVED_DISTANCE;

    for (size_t i = 0; i < m->count; i++) {
        const mapping_t *item = &m->items[i];
        uint64_t address, distance;

        if (!item->is_reserved || item->end - item->start < MIN_RESERVED_SIZE || max < size)
            continue;
        address = item->start + (item->end - item->start) / 2;
        if (address < min)
            address = min + GRANULARITY - 1;
        if (address > max - size)
            address = max - size;
        address &= ~(GRANULARITY - 1);
        if (address < min || address <= item->start || address + size >= item->end)
            continue;
        distance = address - item->start;
        if (item->end - (address + size) < distance)
            distance = item->end - (address + size);
        if (distance > best_distance) {
            best = address;
            best_distance = distance;
        }
    }
    return best;
}

/* Was this memory taken by find_reserved_space()? */
static bool was_reserved(const mappings_t *m, uint64_t address, size_t size)
{
    for (size_t i = 0; i < m->count; i++) {
        const mapping_t *item = &m->items[i];

        if (item->is_reserved && item->end - item->start >= MIN_RESERVED_DISTANCE &&
            (item->end == address || item->start == address + size))
            return true;
    }
    return false;
}

/* Stop the target such that one of its threads can run system calls */
static int stop_for_syscall(stopped_t *s, mappings_t *m, pid_t target, const tracee_t **thread,
                            struct user_regs_struct *regs, uint64_t *instruction)
{
    for (int i = 0; i < MAX_TRIES; i++) {
        int ret = stop_all(s, target);
        if (ret != SM_INJECT_OK)
            return ret;
        if (!read_mappings(target, m)) {
            free(m->items);
            resume_all(s);
            return SM_INJECT_NO_ATTACH;
        }
        /* Usually there is one that is waiting. Only use others if there is none for some time. */
        *thread = find_thread(s, m, i > MAX_TRIES / 4, regs, instruction);
        if (*thread)
            return SM_INJECT_OK;
        free(m->items);
        resume_all(s);
        usleep(RETRY_DELAY);
    }
    show_error("no thread of %d can run a system call.\n", target);
    return SM_INJECT_NO_THREAD;
}

static bool is_error(int64_t result)
{
    return result < 0 && result >= -4095;
}

int sm_target_alloc(pid_t target, uint64_t near, uint64_t limit, size_t size, int prot,
                    uint64_t *address)
{
    const long page_size = sysconf(_SC_PAGESIZE);
    uint64_t min = LOWEST_ADDRESS, max = HIGHEST_ADDRESS;
    struct user_regs_struct regs;
    const tracee_t *thread;
    uint64_t instruction, wanted;
    int64_t result = 0;
    int fixed_flag = 0;
    mappings_t mappings;
    stopped_t stopped;
    int ret;

    if (size == 0 || size > MAX_DISTANCE)
        return SM_INJECT_NO_SPACE;
    size = (size + page_size - 1) & ~(size_t)(page_size - 1);
    ret = stop_for_syscall(&stopped, &mappings, target, &thread, &regs, &instruction);
    if (ret != SM_INJECT_OK)
        return ret;

    if (regs.cs == CS_32BIT && (limit == 0 || limit > 1UL << 32))
        limit = 1UL << 32;
    /* in 32-bit code, relative jumps wrap around and reach everything */
    if (near && (limit == 0 || limit > 1UL << 32)) {
        min = near > MAX_DISTANCE ? near - MAX_DISTANCE : min;
        max = near + MAX_DISTANCE < max ? near + MAX_DISTANCE : max;
    }
    if (limit && max > limit)
        max = limit;
    wanted = 0;
    /* without any condition, the kernel knows best where to put it */
    if (near || limit) {
        wanted = find_space(&mappings, near ? near : max / 2, min, max, size);
        fixed_flag = FIXED_NOREPLACE;
        if (!wanted) {
            wanted = find_reserved_space(&mappings, min, max, size);
            fixed_flag = MAP_FIXED;
        }
        if (!wanted)
            ret = SM_INJECT_NO_SPACE;
    }
    if (ret == SM_INJECT_OK) {
        const uint64_t args[6] = { wanted, size, prot, MAP_PRIVATE | MAP_ANONYMOUS | fixed_flag,
                                   regs.cs == CS_32BIT ? 0xffffffff : -1UL, 0 };

        if (!run_syscall(thread, &regs, instruction, CALL_MMAP, args, &result))
            ret = SM_INJECT_NO_THREAD;
        else if (is_error(result)) {
            show_error("cannot allocate memory in the target: %s\n", strerror(-result));
            ret = SM_INJECT_NO_SYSCALL;
        }
        else if (wanted && (uint64_t)result != wanted) {
            /* Linux before 4.17 does not know the flag, and used another address */
            const uint64_t unmap_args[6] = { result, size, 0, 0, 0, 0 };
            run_syscall(thread, &regs, instruction, CALL_MUNMAP, unmap_args, &result);
            ret = SM_INJECT_NO_SPACE;
        }
        else
            *address = result;
    }
    free(mappings.items);
    resume_all(&stopped);
    return ret;
}

/* Is a thread executing code after `start` and before `end`? */
static bool is_executing(const stopped_t *s, uint64_t start, uint64_t end)
{
    for (size_t i = 0; i < s->count; i++) {
        struct user_regs_struct regs;
        if (ptrace(PTRACE_GETREGS, s->threads[i].tid, NULL, &regs) != -1 && regs.rip > start && regs.rip < end)
            return true;
    }
    return false;
}

int sm_target_free(pid_t target, uint64_t address, size_t size)
{
    const long page_size = sysconf(_SC_PAGESIZE);
    struct user_regs_struct regs;
    const tracee_t *thread;
    uint64_t instruction;
    int64_t result;
    mappings_t mappings;
    stopped_t stopped;

    size = (size + page_size - 1) & ~(size_t)(page_size - 1);
    for (int i = 0; i < MAX_TRIES; i++) {
        int ret = stop_for_syscall(&stopped, &mappings, target, &thread, &regs, &instruction);
        if (ret != SM_INJECT_OK)
            return ret;
        if (is_executing(&stopped, address - 1, address + size))
            ret = SM_INJECT_BUSY;
        else {
            /* give it back to who had reserved it */
            const bool reserve = was_reserved(&mappings, address, size);
            const uint64_t args[6] = { address, size, PROT_NONE,
                                       MAP_PRIVATE | MAP_ANONYMOUS | MAP_NORESERVE | MAP_FIXED,
                                       regs.cs == CS_32BIT ? 0xffffffff : -1UL, 0 };
            if (!run_syscall(thread, &regs, instruction, reserve ? CALL_MMAP : CALL_MUNMAP, args, &result))
                ret = SM_INJECT_NO_THREAD;
            else if (is_error(result))
                ret = SM_INJECT_NO_SYSCALL;
        }
        free(mappings.items);
        resume_all(&stopped);
        if (ret != SM_INJECT_BUSY)
            return ret;
        usleep(RETRY_DELAY);
    }
    return SM_INJECT_BUSY;
}

int sm_target_protect(pid_t target, uint64_t address, size_t size, int prot)
{
    const uint64_t page_size = sysconf(_SC_PAGESIZE);
    const uint64_t start = address & ~(page_size - 1);
    const uint64_t args[6] = { start, address + size - start, prot, 0, 0, 0 };
    struct user_regs_struct regs;
    const tracee_t *thread;
    uint64_t instruction;
    int64_t result;
    mappings_t mappings;
    stopped_t stopped;
    int ret = stop_for_syscall(&stopped, &mappings, target, &thread, &regs, &instruction);

    if (ret != SM_INJECT_OK)
        return ret;
    if (!run_syscall(thread, &regs, instruction, CALL_MPROTECT, args, &result))
        ret = SM_INJECT_NO_THREAD;
    else if (is_error(result))
        ret = SM_INJECT_NO_SYSCALL;
    free(mappings.items);
    resume_all(&stopped);
    return ret;
}

int sm_target_patch(pid_t target, size_t count, const uint64_t *addresses, const size_t *lengths,
                    const uint8_t *data)
{
    stopped_t stopped;
    uint8_t *old_data;
    size_t total = 0;
    int ret = SM_INJECT_BUSY;

    for (size_t i = 0; i < count; i++)
        total += lengths[i];
    if ((old_data = malloc(total + 1)) == NULL)
        return SM_INJECT_NO_ACCESS;

    for (int try = 0; try < MAX_TRIES && ret == SM_INJECT_BUSY; try++) {
        size_t pos = 0, written = 0;

        if (try > 0)
            usleep(RETRY_DELAY);
        if ((ret = stop_all(&stopped, target)) != SM_INJECT_OK)
            break;
        for (size_t i = 0; i < count && ret == SM_INJECT_OK; i++) {
            /* a thread that is right at the start continues with the new code */
            if (is_executing(&stopped, addresses[i], addresses[i] + lengths[i]))
                ret = SM_INJECT_BUSY;
            else if (!read_mem(&stopped, addresses[i], old_data + pos, lengths[i]))
                ret = SM_INJECT_NO_ACCESS;
            pos += lengths[i];
        }
        pos = 0;
        for (; written < count && ret == SM_INJECT_OK; written++) {
            if (!write_mem(&stopped, addresses[written], data + pos, lengths[written]))
                ret = SM_INJECT_NO_ACCESS;
            pos += lengths[written];
        }
        if (ret == SM_INJECT_NO_ACCESS) {
            pos = 0;
            for (size_t i = 0; i < written; i++) {
                write_mem(&stopped, addresses[i], old_data + pos, lengths[i]);
                pos += lengths[i];
            }
        }
        resume_all(&stopped);
    }
    free(old_data);
    return ret;
}

#else /* not supported */

int sm_target_alloc(pid_t target, uint64_t near, uint64_t limit, size_t size, int prot,
                    uint64_t *address)
{
    return SM_INJECT_UNSUPPORTED;
}

int sm_target_free(pid_t target, uint64_t address, size_t size)
{
    return SM_INJECT_UNSUPPORTED;
}

int sm_target_protect(pid_t target, uint64_t address, size_t size, int prot)
{
    return SM_INJECT_UNSUPPORTED;
}

int sm_target_patch(pid_t target, size_t count, const uint64_t *addresses, const size_t *lengths,
                    const uint8_t *data)
{
    return SM_INJECT_UNSUPPORTED;
}

#endif
