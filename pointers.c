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


/* The search goes backwards. The first level has all pointers to the address or
   to a place shortly before it, the next one has all pointers to those pointers,
   and so on. Each level reads the whole memory once and keeps only what it found,
   because a list of all pointers of a game would need too much memory. */

#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif

#include "config.h"

#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include "common.h"
#include "pointers.h"

/* The threads read blocks of this size */
#define BLOCK_BYTES ((size_t)1 << 20)

#define MAX_THREADS 8

/* The largest number of locations that a level keeps for the next one */
#define MAX_LOCATIONS ((size_t)1 << 20)

/* A pointer can lead to several locations of the previous level. Only those with the shortest
   distance to the address are used, see set_distance(). */
#define MAX_SUCCESSORS 4

/* Routes that begin with the same static pointer */
#define MAX_ROUTES_PER_POINTER 32

/* Each level counts its locations by distance, so this limits the memory for that */
#define MAX_DISTANCE ((uint64_t)1 << 24)

/* One bit for each page of 256 GiB. Pages with that distance share their bit. */
#define PAGE_SHIFT 12
#define FILTER_BITS ((uint64_t)1 << 26)

typedef struct {
    uint64_t address;
    uint64_t value;             /* of the pointer at this address */
    uint32_t successor;         /* index of the first location that it leads to */
    uint32_t num_successors;
    uint32_t distance;          /* to the address, see set_distance() */
} location_t;

typedef struct {
    location_t *items;
    size_t count;
    size_t allocated;
} locations_t;

typedef struct {
    const pointer_search_t *search;
    pointer_status_t *status;
    int mem;
    size_t page_size;
    size_t *block_counts;       /* the number of blocks up to the end of each range */
    size_t num_blocks;
    uint8_t *filter;            /* the pages that pointers of this level lead to */
    uint64_t max_distance;      /* that is possible */
    size_t *distance_counts;    /* locations of this level by their distance */

    unsigned int level;         /* starts with 1 */
    const locations_t *previous;
    size_t next_block;
    size_t num_locations;       /* of this level, without static ones */
    uint64_t distance_limit;    /* gets smaller if there are too many locations */
    int result;
    pthread_mutex_t mutex;      /* to change distance_limit */
} finder_t;

typedef struct {
    finder_t *finder;
    pthread_t thread;
    locations_t locations;
    locations_t statics;
    uint64_t distance_limit;    /* that was applied to `locations` */
} worker_t;


static bool append(locations_t *list, const location_t *location)
{
    if (list->count == list->allocated) {
        size_t allocated = list->allocated ? 2 * list->allocated : 256;
        location_t *items = realloc(list->items, allocated * sizeof(*items));

        if (items == NULL)
            return false;
        list->items = items;
        list->allocated = allocated;
    }
    list->items[list->count++] = *location;
    return true;
}

static void free_locations(locations_t *list)
{
    free(list->items);
    memset(list, 0, sizeof(*list));
}

/* Return the index of the first location that is not before the address */
static size_t find_location(const locations_t *list, uint64_t address)
{
    size_t low = 0, high = list->count;

    while (low < high) {
        size_t middle = low + (high - low) / 2;

        if (list->items[middle].address < address)
            low = middle + 1;
        else
            high = middle;
    }
    return low;
}

static bool is_in_ranges(const uint64_t *ranges, size_t count, uint64_t address)
{
    size_t low = 0, high = count;

    while (low < high) {
        size_t middle = low + (high - low) / 2;

        if (ranges[2 * middle + 1] <= address)
            low = middle + 1;
        else
            high = middle;
    }
    return low < count && ranges[2 * low] <= address;
}

static void set_result(finder_t *finder, int result)
{
    int expected = SM_POINTERS_OK;

    __atomic_compare_exchange_n(&finder->result, &expected, result, false,
                                __ATOMIC_RELAXED, __ATOMIC_RELAXED);
}

static void remove_large_distances(locations_t *list, uint64_t limit)
{
    size_t count = 0;

    for (size_t i = 0; i < list->count; i++) {
        if (list->items[i].distance <= limit)
            list->items[count++] = list->items[i];
    }
    list->count = count;
}

/* Choose the largest limit that leaves at most MAX_LOCATIONS. Distance 0 is always allowed. */
static void reduce_distance_limit(finder_t *finder)
{
    pthread_mutex_lock(&finder->mutex);
    if (__atomic_load_n(&finder->num_locations, __ATOMIC_RELAXED) > 2 * MAX_LOCATIONS) {
        uint64_t limit = 0;
        size_t count = __atomic_load_n(&finder->distance_counts[0], __ATOMIC_RELAXED);

        while (limit < finder->distance_limit) {
            size_t more = __atomic_load_n(&finder->distance_counts[limit + 1], __ATOMIC_RELAXED);

            if (count + more > MAX_LOCATIONS)
                break;
            count += more;
            limit++;
        }
        __atomic_store_n(&finder->distance_limit, limit, __ATOMIC_RELAXED);
        __atomic_store_n(&finder->num_locations, count, __ATOMIC_RELAXED);
    }
    pthread_mutex_unlock(&finder->mutex);
}

/* The distance of a location is the smallest sum of the offsets that lead from it to the address.
   Routes that only work by chance often lead over other objects near the right one, and need a
   large offset to get from there to the address. The offsets of the right route are mostly small,
   but a single one can be large. */
static void set_distance(location_t *location, const locations_t *previous)
{
    const location_t *items = previous->items + location->successor;
    uint64_t best = UINT32_MAX;

    /* the offsets are in ascending order */
    for (size_t i = 0; i < location->num_successors && items[i].address - location->value < best; i++)
        best = MIN(best, items[i].address - location->value + items[i].distance);
    location->distance = best;
}

/* Returns false if there is no memory left */
static bool check_pointer(worker_t *worker, uint64_t address, uint64_t value, const locations_t *levels)
{
    finder_t *finder = worker->finder;
    const pointer_search_t *search = finder->search;
    const locations_t *previous = finder->previous;
    location_t location = { .address = address, .value = value };
    size_t i = find_location(previous, value);

    if (i == previous->count || previous->items[i].address - value > search->max_offset)
        return true;

    location.successor = i;
    location.num_successors = find_location(previous, value + search->max_offset + 1) - i;
    set_distance(&location, previous);

    if (is_in_ranges(search->static_ranges, search->num_static_ranges, address))
        return append(&worker->statics, &location);

    if (finder->level == search->max_level)
        return true; /* there is no next level */

    const uint64_t limit = __atomic_load_n(&finder->distance_limit, __ATOMIC_RELAXED);
    if (limit != worker->distance_limit) {
        remove_large_distances(&worker->locations, limit);
        worker->distance_limit = limit;
    }
    if (location.distance > limit)
        return true;

    /* A longer route over the same location is only better if it has a shorter distance. Then the
       other one probably works by chance. This also prevents endless routes. */
    for (unsigned int level = 0; level < finder->level; level++) {
        i = find_location(&levels[level], address);
        if (i < levels[level].count && levels[level].items[i].address == address &&
            location.distance >= levels[level].items[i].distance)
            return true;
    }

    __atomic_fetch_add(&finder->distance_counts[location.distance], 1, __ATOMIC_RELAXED);
    if (__atomic_add_fetch(&finder->num_locations, 1, __ATOMIC_RELAXED) > 2 * MAX_LOCATIONS)
        reduce_distance_limit(finder);
    return append(&worker->locations, &location);
}

static bool check_block(worker_t *worker, uint64_t address, const char *data, size_t size)
{
    const finder_t *finder = worker->finder;
    const locations_t *previous = finder->previous;
    const size_t pointer_size = finder->search->pointer_size;
    const uint64_t max_offset = finder->search->max_offset;
    const uint64_t first = previous->items[0].address;
    const uint64_t lowest = first > max_offset ? first - max_offset : 1; /* NULL is no pointer */
    const uint64_t highest = previous->items[previous->count - 1].address;
    /* the previous levels are in front of this one */
    const locations_t *levels = previous - (finder->level - 1);

    for (size_t pos = 0; pos + pointer_size <= size; pos += pointer_size) {
        uint64_t value;

        if (pointer_size == 8) {
            memcpy(&value, data + pos, 8);
        } else {
            uint32_t value32;
            memcpy(&value32, data + pos, 4);
            value = value32;
        }
        if (value < lowest || value > highest)
            continue;

        const uint64_t bit = (value >> PAGE_SHIFT) % FILTER_BITS;
        if (!(finder->filter[bit / 8] & (1 << bit % 8)))
            continue;
        if (!check_pointer(worker, address + pos, value, levels))
            return false;
    }
    return true;
}

/* Some pages may not be readable, or the memory was freed. Those are skipped. */
static int read_block(worker_t *worker, uint64_t address, uint64_t end, char *buffer)
{
    const finder_t *finder = worker->finder;

    while (address < end) {
        ssize_t size = pread64(finder->mem, buffer, end - address, address);

        if (size == 0)
            return SM_POINTERS_NO_ACCESS; /* the process has exited */
        if (size < 0) {
            if (errno == EINTR)
                continue;
            size = 0;
        }
        size -= size % finder->search->pointer_size;
        if (size == 0) {
            address = (address / finder->page_size + 1) * finder->page_size;
            continue;
        }
        if (!check_block(worker, address, buffer, size))
            return SM_POINTERS_NO_MEMORY;
        address += size;
    }
    return SM_POINTERS_OK;
}

static void *run_worker(void *arg)
{
    worker_t *worker = arg;
    finder_t *finder = worker->finder;
    const pointer_search_t *search = finder->search;
    char *buffer = malloc(BLOCK_BYTES);
    size_t range = 0;

    if (buffer == NULL)
        set_result(finder, SM_POINTERS_NO_MEMORY);

    while (__atomic_load_n(&finder->result, __ATOMIC_RELAXED) == SM_POINTERS_OK) {
        const size_t block = __atomic_fetch_add(&finder->next_block, 1, __ATOMIC_RELAXED);
        uint64_t start, end;
        double progress;
        int result;

        if (block >= finder->num_blocks)
            break;
        if (__atomic_load_n(&finder->status->stop, __ATOMIC_RELAXED)) {
            set_result(finder, SM_POINTERS_STOPPED);
            break;
        }
        /* the blocks of a thread are in ascending order */
        while (finder->block_counts[range] <= block)
            range++;
        start = search->ranges[2 * range];
        end = search->ranges[2 * range + 1];
        start += (block - (range ? finder->block_counts[range - 1] : 0)) * BLOCK_BYTES;
        end = MIN(end, start + BLOCK_BYTES);

        result = read_block(worker, start, end, buffer);
        if (result != SM_POINTERS_OK)
            set_result(finder, result);

        progress = (finder->level - 1 + (double)block / finder->num_blocks) / search->max_level;
        __atomic_store(&finder->status->progress, &progress, __ATOMIC_RELAXED);
    }
    free(buffer);
    return NULL;
}

static int compare_addresses(const void *a, const void *b)
{
    const uint64_t first = ((const location_t *)a)->address;
    const uint64_t second = ((const location_t *)b)->address;

    return (first > second) - (first < second);
}

/* Move the locations of all threads to one list */
static bool merge(locations_t *result, worker_t *workers, size_t num_workers, bool is_static)
{
    size_t count = 0;

    for (size_t i = 0; i < num_workers; i++)
        count += (is_static ? &workers[i].statics : &workers[i].locations)->count;
    if (count == 0)
        return true;
    if ((result->items = malloc(count * sizeof(*result->items))) == NULL)
        return false;
    result->allocated = count;

    for (size_t i = 0; i < num_workers; i++) {
        locations_t *list = is_static ? &workers[i].statics : &workers[i].locations;

        if (list->count > 0)
            memcpy(result->items + result->count, list->items, list->count * sizeof(*list->items));
        result->count += list->count;
        free_locations(list);
    }
    return true;
}

/* Set or clear the bits of all pages with pointers to these locations */
static void change_filter(const finder_t *finder, bool is_wanted)
{
    const uint64_t max_offset = finder->search->max_offset;

    for (size_t i = 0; i < finder->previous->count; i++) {
        const uint64_t address = finder->previous->items[i].address;
        const uint64_t last = address >> PAGE_SHIFT;

        for (uint64_t page = (address > max_offset ? address - max_offset : 0) >> PAGE_SHIFT;
             page <= last; page++) {
            const uint64_t bit = page % FILTER_BITS;

            if (is_wanted)
                finder->filter[bit / 8] |= 1 << bit % 8;
            else
                finder->filter[bit / 8] = 0;
        }
    }
}

static int search_level(finder_t *finder, worker_t *workers, size_t num_workers,
                        locations_t *locations, locations_t *statics)
{
    size_t num_threads = 0;
    sigset_t all_signals, old_signals;
    bool is_merged;

    finder->next_block = 0;
    finder->num_locations = 0;
    finder->distance_limit = finder->max_distance;
    memset(finder->distance_counts, 0, (finder->max_distance + 1) * sizeof(*finder->distance_counts));
    change_filter(finder, true);

    /* the new threads inherit the mask: signals are for the threads of the front-end */
    sigfillset(&all_signals);
    pthread_sigmask(SIG_SETMASK, &all_signals, &old_signals);
    for (size_t i = 0; i < num_workers; i++)
        workers[i].distance_limit = finder->distance_limit;
    while (num_threads + 1 < num_workers &&
           pthread_create(&workers[num_threads + 1].thread, NULL, run_worker, &workers[num_threads + 1]) == 0)
        num_threads++;
    pthread_sigmask(SIG_SETMASK, &old_signals, NULL);

    run_worker(&workers[0]); /* this thread helps too */
    for (size_t i = 1; i <= num_threads; i++)
        pthread_join(workers[i].thread, NULL);
    change_filter(finder, false);

    for (size_t i = 0; i < num_workers; i++) {
        if (workers[i].distance_limit != finder->distance_limit)
            remove_large_distances(&workers[i].locations, finder->distance_limit);
    }
    is_merged = merge(locations, workers, num_workers, false);
    is_merged = merge(statics, workers, num_workers, true) && is_merged;
    if (finder->result == SM_POINTERS_OK && !is_merged)
        return SM_POINTERS_NO_MEMORY;

    if (locations->count > 0)
        qsort(locations->items, locations->count, sizeof(*locations->items), compare_addresses);
    return finder->result;
}

typedef struct {
    const locations_t *levels;  /* the first one only has the address that was searched for */
    uint64_t *routes;
    size_t route_size;
    size_t num_routes;
    uint64_t start;
    uint64_t offsets[SM_POINTERS_MAX_LEVEL];
    unsigned int num_offsets;   /* of the whole route */
} writer_t;

/* `level` is the one of the location. Returns the number of routes. */
static size_t write_routes(writer_t *writer, const location_t *location, unsigned int level, size_t max_routes)
{
    size_t count = 0;

    if (level == 0) {
        uint64_t *route = writer->routes + writer->num_routes * writer->route_size;

        route[0] = writer->start;
        route[1] = writer->num_offsets;
        memcpy(route + 2, writer->offsets, writer->num_offsets * sizeof(*route));
        writer->num_routes++;
        return 1;
    }

    /* the best ones in ascending order */
    const location_t *items = writer->levels[level - 1].items + location->successor;
    size_t best[MAX_SUCCESSORS];
    uint64_t best_distances[MAX_SUCCESSORS];
    size_t num_best = 0;

    for (size_t i = 0; i < location->num_successors; i++) {
        const uint64_t distance = items[i].address - location->value + items[i].distance;
        size_t pos = num_best;

        if (num_best == MAX_SUCCESSORS) {
            if (distance >= best_distances[--pos])
                continue;
        } else {
            num_best++;
        }
        for (; pos > 0 && best_distances[pos - 1] > distance; pos--) {
            best[pos] = best[pos - 1];
            best_distances[pos] = best_distances[pos - 1];
        }
        best[pos] = i;
        best_distances[pos] = distance;
    }

    for (size_t i = 0; i < num_best && count < max_routes; i++) {
        const location_t *next = &items[best[i]];
        /* leave some routes for the others, because this one can be wrong */
        const size_t share = (max_routes - count + num_best - i - 1) / (num_best - i);

        writer->offsets[writer->num_offsets - level] = next->address - location->value;
        count += write_routes(writer, next, level - 1, share);
    }
    return count;
}

typedef struct {
    uint32_t distance;
    size_t index;
} order_t;

static int compare_distances(const void *a, const void *b)
{
    const order_t *first = a, *second = b;

    if (first->distance != second->distance)
        return first->distance < second->distance ? -1 : 1;
    return (first->index > second->index) - (first->index < second->index);
}

/* Write the routes from the static pointers of a level. Those with the shortest distance come first. */
static bool write_level(writer_t *writer, const locations_t *statics, unsigned int level, size_t max_routes)
{
    order_t *order;
    size_t count = 0;

    if (statics->count == 0 || max_routes == 0)
        return true;
    if ((order = malloc(statics->count * sizeof(*order))) == NULL)
        return false;
    for (size_t i = 0; i < statics->count; i++) {
        order[i].distance = statics->items[i].distance;
        order[i].index = i;
    }
    qsort(order, statics->count, sizeof(*order), compare_distances);

    writer->num_offsets = level;
    for (size_t i = 0; i < statics->count && count < max_routes; i++) {
        const location_t *location = &statics->items[order[i].index];

        writer->start = location->address;
        count += write_routes(writer, location, level, MIN(MAX_ROUTES_PER_POINTER, max_routes - count));
    }
    free(order);
    return true;
}

static size_t choose_num_workers(size_t num_blocks)
{
    /* one CPU is left for the game */
    const long num_cpus = sysconf(_SC_NPROCESSORS_ONLN);
    const size_t num_workers = num_cpus > 2 ? MIN(num_cpus - 1, MAX_THREADS) : 1;

    return MAX(MIN(num_workers, num_blocks), 1);
}

int sm_find_pointers(pid_t target, const pointer_search_t *search, pointer_status_t *status,
                     uint64_t *routes, size_t max_routes, size_t *num_routes)
{
    finder_t finder = { .search = search, .status = status, .result = SM_POINTERS_OK };
    worker_t workers[MAX_THREADS];
    locations_t levels[SM_POINTERS_MAX_LEVEL + 1];
    locations_t statics[SM_POINTERS_MAX_LEVEL + 1];
    const location_t destination = { .address = search->address };
    const double finished = 1;
    unsigned int num_levels = 0;
    size_t num_workers;
    char path[32];
    int result = SM_POINTERS_NO_MEMORY;

    *num_routes = 0;
    if ((search->pointer_size != 4 && search->pointer_size != 8) || search->max_offset >= 1 << 24 ||
        search->max_level < 1 || search->max_level > SM_POINTERS_MAX_LEVEL)
        return SM_POINTERS_INVALID;

    snprintf(path, sizeof(path), "/proc/%d/mem", (int)target);
    if ((finder.mem = open(path, O_RDONLY | O_CLOEXEC)) == -1)
        return SM_POINTERS_NO_ACCESS;

    memset(workers, 0, sizeof(workers));
    memset(levels, 0, sizeof(levels));
    memset(statics, 0, sizeof(statics));
    pthread_mutex_init(&finder.mutex, NULL);
    finder.max_distance = MIN(search->max_level * search->max_offset, MAX_DISTANCE);
    finder.page_size = sysconf(_SC_PAGESIZE);
    finder.block_counts = calloc(search->num_ranges + 1, sizeof(*finder.block_counts));
    finder.filter = calloc(FILTER_BITS / 8, 1);
    finder.distance_counts = calloc(finder.max_distance + 1, sizeof(*finder.distance_counts));
    if (finder.block_counts == NULL || finder.filter == NULL || finder.distance_counts == NULL ||
        !append(&levels[0], &destination))
        goto out;

    for (size_t i = 0; i < search->num_ranges; i++) {
        finder.num_blocks += (search->ranges[2 * i + 1] - search->ranges[2 * i] + BLOCK_BYTES - 1) / BLOCK_BYTES;
        finder.block_counts[i] = finder.num_blocks;
    }
    num_workers = choose_num_workers(finder.num_blocks);
    for (size_t i = 0; i < num_workers; i++)
        workers[i].finder = &finder;

    while (num_levels < search->max_level && levels[num_levels].count > 0) {
        finder.previous = &levels[num_levels];
        finder.level = ++num_levels;
        result = search_level(&finder, workers, num_workers, &levels[num_levels], &statics[num_levels]);
        if (result != SM_POINTERS_OK)
            goto out;
    }

    writer_t writer = { .levels = levels, .routes = routes, .route_size = search->max_level + 2 };
    result = SM_POINTERS_OK;
    for (unsigned int level = 1; level <= num_levels; level++) {
        /* Short routes are more likely to be right. What a level does not need is left for the longer ones. */
        const size_t left = max_routes - writer.num_routes;
        const size_t share = level < num_levels ? left - left / 2 : left;

        if (!write_level(&writer, &statics[level], level, share)) {
            result = SM_POINTERS_NO_MEMORY;
            goto out;
        }
    }
    *num_routes = writer.num_routes;
    __atomic_store(&status->progress, &finished, __ATOMIC_RELAXED);

out:
    for (size_t i = 0; i < MAX_THREADS; i++) {
        free_locations(&workers[i].locations);
        free_locations(&workers[i].statics);
    }
    for (size_t i = 0; i <= SM_POINTERS_MAX_LEVEL; i++) {
        free_locations(&levels[i]);
        free_locations(&statics[i]);
    }
    free(finder.block_counts);
    free(finder.filter);
    free(finder.distance_counts);
    pthread_mutex_destroy(&finder.mutex);
    close(finder.mem);
    return result;
}
