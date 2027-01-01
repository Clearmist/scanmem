/*
    Find pointers that lead to an address of another process.

    This file is part of libscanmem.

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


#ifndef POINTERS_H
#define POINTERS_H

#include <stddef.h>
#include <stdint.h>
#include <sys/types.h>

/* The results of sm_find_pointers(). GameConqueror uses the numbers. */
typedef enum {
    SM_POINTERS_OK = 0,         /* also if nothing was found */
    SM_POINTERS_NO_ACCESS = 1,  /* the process is gone, or no permission */
    SM_POINTERS_NO_MEMORY = 2,
    SM_POINTERS_STOPPED = 3,    /* the stop flag was set */
    SM_POINTERS_INVALID = 4,    /* bad arguments */
} pointers_result_t;

#define SM_POINTERS_MAX_LEVEL 16

typedef struct {
    uint64_t address;               /* what the pointers have to lead to */
    uint64_t max_offset;            /* that is added after each pointer */
    uint32_t pointer_size;          /* 4 or 8 bytes */
    uint32_t max_level;             /* how many pointers can follow each other */
    /* Pairs of start and end address. They are in ascending order and do not overlap. */
    const uint64_t *ranges;         /* memory that can have pointers */
    size_t num_ranges;
    const uint64_t *static_ranges;  /* where the first pointer has to be, e.g. variables of a program */
    size_t num_static_ranges;
} pointer_search_t;

/* Another thread can use this during the search */
typedef struct {
    double progress;                /* from 0 to 1 */
    int stop;                       /* set this to stop the search */
} pointer_status_t;

/* Find routes from static memory to an address. The process keeps running, so
 * its memory can change meanwhile and the caller should check the routes.
 *
 * Each route takes up `max_level` + 2 numbers in `routes`: the address of the
 * first pointer, the number of offsets, and the offsets in the order in which
 * they are used. The value of a pointer plus its offset is the address of the
 * next pointer, or the address that was searched for. There is room for
 * `max_routes` of them. If there are more, short ones with a small sum
 * of their offsets are preferred. */
int sm_find_pointers(pid_t target, const pointer_search_t *search, pointer_status_t *status,
                     uint64_t *routes, size_t max_routes, size_t *num_routes);

#endif /* POINTERS_H */
