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

#ifndef INJECT_H
#define INJECT_H

#include <stddef.h>
#include <stdint.h>
#include <sys/types.h>

/* The results of all functions in this file. GameConqueror uses the numbers. */
typedef enum {
    SM_INJECT_OK = 0,
    SM_INJECT_UNSUPPORTED = 1,  /* only x86 programs on x86-64 Linux are supported */
    SM_INJECT_NO_ATTACH = 2,    /* the process is gone, or no permission */
    SM_INJECT_NO_THREAD = 3,    /* no thread can run a system call for us */
    SM_INJECT_NO_SPACE = 4,     /* no free addresses in reach */
    SM_INJECT_NO_SYSCALL = 5,   /* the system call failed */
    SM_INJECT_BUSY = 6,         /* a thread does not leave the memory to change */
    SM_INJECT_NO_ACCESS = 7,    /* the memory cannot be read or written */
} inject_result_t;

/* Allocate memory in the target. If `near` is not 0, all of it is within 2 GiB
 * of that address. If `limit` is not 0, all of it is below that address. `prot`
 * has the PROT_* flags of mmap(). The address is stored in `address`. */
int sm_target_alloc(pid_t target, uint64_t near, uint64_t limit, size_t size, int prot,
                    uint64_t *address);

/* Free what sm_target_alloc() allocated. SM_INJECT_BUSY means that a thread
 * is executing it. Then it stays allocated. */
int sm_target_free(pid_t target, uint64_t address, size_t size);

/* Change the access to all pages that have some of this memory, see mprotect() */
int sm_target_protect(pid_t target, uint64_t address, size_t size, int prot);

/* Write `count` blocks of memory, also to read-only memory such as code. All
 * threads are stopped meanwhile, so none of them sees only a part of it.
 * `data` has the bytes of all blocks, one after the other. Either all blocks
 * are written or none. */
int sm_target_patch(pid_t target, size_t count, const uint64_t *addresses, const size_t *lengths,
                    const uint8_t *data);

#endif /* INJECT_H */
