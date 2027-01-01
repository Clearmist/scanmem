/*
    Test the search for pointers, with this process as the target.

    This program is free software: you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation, either version 3 of the License, or
    (at your option) any later version.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU General Public License for more details.

    You should have received a copy of the GNU General Public License
    along with this program.  If not, see <http://www.gnu.org/licenses/>.
*/

#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif

#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#include "pointers.h"

#define HEAP_BYTES ((size_t)64 << 20)
#define STATIC_BYTES ((size_t)1 << 16)
#define MAX_LEVEL 6
#define MAX_ROUTES 1000

static int errors = 0;
static char *heap, *statics;
static uint64_t routes[MAX_ROUTES * (MAX_LEVEL + 2)];
static size_t num_routes;
static pointer_status_t status;

#define CHECK(condition) do { \
    if (!(condition)) { \
        errors++; \
        printf("FAILED in line %d: %s (%zu routes)\n", __LINE__, #condition, num_routes); \
    } \
} while (0)

static void clear(void)
{
    memset(heap, 0, HEAP_BYTES);
    memset(statics, 0, STATIC_BYTES);
}

static void put(char *address, const char *value, size_t size)
{
    uint64_t number = (uintptr_t)value;
    memcpy(address, &number, size); /* the tests with 4 bytes need little endian */
}

static int find_in(pid_t pid, const char *address, uint64_t max_offset, unsigned int max_level, size_t max_routes,
                   uint32_t pointer_size)
{
    uint64_t ranges[4], static_range[2] = { (uintptr_t)statics, (uintptr_t)statics + STATIC_BYTES };
    const uint64_t heap_range[2] = { (uintptr_t)heap, (uintptr_t)heap + HEAP_BYTES };
    const bool is_static_first = statics < heap;
    pointer_search_t search = {
        .address = (uintptr_t)address, .max_offset = max_offset, .pointer_size = pointer_size,
        .max_level = max_level, .ranges = ranges, .num_ranges = 2,
        .static_ranges = static_range, .num_static_ranges = 1
    };

    memcpy(ranges, is_static_first ? static_range : heap_range, sizeof(heap_range));
    memcpy(ranges + 2, is_static_first ? heap_range : static_range, sizeof(heap_range));
    memset(routes, 0, sizeof(routes));
    status.progress = 0;
    return sm_find_pointers(pid, &search, &status, routes, max_routes, &num_routes);
}

static int find(const char *address, uint64_t max_offset, unsigned int max_level)
{
    return find_in(getpid(), address, max_offset, max_level, MAX_ROUTES, sizeof(void *));
}

/* a route is `max_level` + 2 numbers */
static bool is_route(size_t index, unsigned int max_level, const char *start, unsigned int count,
                     const uint64_t *offsets)
{
    const uint64_t *route = routes + index * (max_level + 2);

    return index < num_routes && route[0] == (uintptr_t)start && route[1] == count &&
           memcmp(route + 2, offsets, count * sizeof(*offsets)) == 0;
}

/* Build a route with the given offsets. The objects are in different blocks of memory. */
static char *build_route(char *start, unsigned int count, const uint64_t *offsets, size_t pointer_size)
{
    char *location = start;

    for (unsigned int i = 0; i < count; i++) {
        char *object = heap + (((i * 7 + 3) % 11 + 1) << 20) * 5 + 4096;

        put(location, object, pointer_size);
        location = object + offsets[i];
    }
    return location;
}

static void test_levels(void)
{
    const uint64_t offsets[MAX_LEVEL] = { 0xb8, 0, 0x90, 0x60, 0x28, 0x10 };
    const unsigned int counts[] = { 1, 3, 6 };

    for (size_t i = 0; i < 3; i++) {
        char *address;

        clear();
        address = build_route(statics + 0x100, counts[i], offsets, sizeof(void *));
        CHECK(find(address, 0x400, MAX_LEVEL) == SM_POINTERS_OK);
        CHECK(num_routes == 1 && is_route(0, MAX_LEVEL, statics + 0x100, counts[i], offsets));
        CHECK(status.progress == 1);
        if (counts[i] > 1) {
            CHECK(find(address, 0x400, counts[i] - 1) == SM_POINTERS_OK);
            CHECK(num_routes == 0);
        }
    }
}

static void test_offset_limit(void)
{
    const uint64_t offsets[] = { 0x100 };
    char *address;

    clear();
    address = build_route(statics, 1, offsets, sizeof(void *));
    CHECK(find(address, 0xff, 2) == SM_POINTERS_OK && num_routes == 0);
    CHECK(find(address, 0x100, 2) == SM_POINTERS_OK && num_routes == 1);
    /* a pointer to a place after the address */
    CHECK(find(address - 0x101, 0x400, 2) == SM_POINTERS_OK && num_routes == 0);
}

static void test_loop(void)
{
    const uint64_t offsets[] = { 8, 0x10 };
    char *a = heap + 0x10000, *b = heap + 0x20000;

    clear();
    put(a + 8, b, sizeof(void *));
    put(b + 8, a, sizeof(void *));  /* e.g. an object and its parent */
    put(b + 0x20, b, sizeof(void *));
    put(statics + 8, a, sizeof(void *));
    CHECK(find(b + 0x10, 0x18, MAX_LEVEL) == SM_POINTERS_OK);
    CHECK(num_routes >= 1 && is_route(0, MAX_LEVEL, statics + 8, 2, offsets));
}

static void test_several_routes(void)
{
    const uint64_t near[] = { 0, 0 }, far[] = { 0x40, 0 };
    char *address = heap + 0x500000, *object = heap + 0x300000;

    /* two pointers of an object lead to the address */
    clear();
    put(object, address, sizeof(void *));
    put(object + 0x40, address, sizeof(void *));
    put(statics, object, sizeof(void *));
    CHECK(find(address, 0x100, 4) == SM_POINTERS_OK);
    CHECK(num_routes == 2 && is_route(0, 4, statics, 2, near) && is_route(1, 4, statics, 2, far));
}

static void test_route_limit(void)
{
    char *address = heap + 0x500400;

    clear();
    for (size_t i = 0; i < 100; i++)
        put(statics + 8 * i, address - 8 * (100 - i), sizeof(void *));
    CHECK(find_in(getpid(), address, 0x400, 3, 10, sizeof(void *)) == SM_POINTERS_OK);
    CHECK(num_routes == 10);
    for (size_t i = 0; i < num_routes; i++)
        CHECK(routes[i * 5 + 2] == 8 * (i + 1)); /* the smallest offsets */
}

/* An object of the right route is a short distance in front of the address by chance. So there is
   a shorter route over the same pointer, but it must not hide the right one. */
static void test_shortcut(void)
{
    const uint64_t offsets[] = { 8, 0x10, 0x20 };
    char *first = heap + 0x100000, *last = heap + 0x300000, *address = last + 0x20;
    char *middle = address - 0xf00;
    bool is_found = false;

    clear();
    put(statics, first, sizeof(void *));
    put(first + 8, middle, sizeof(void *));
    put(middle + 0x10, last, sizeof(void *));
    CHECK(find(address, 0x1000, MAX_LEVEL) == SM_POINTERS_OK);
    for (size_t i = 0; i < num_routes; i++)
        is_found = is_found || is_route(i, MAX_LEVEL, statics, 3, offsets);
    CHECK(is_found);
}

/* Many routes that only work by chance lead over the objects in front of the right one. Their
   first offsets are small, but the offsets that follow are large. */
static void test_crowded(void)
{
    const uint64_t offsets[] = { 0xa90, 0x308, 0x1f8, 0x1c };
    char *address;
    bool is_found = false;

    clear();
    address = build_route(statics + 0x8000, 4, offsets, sizeof(void *));
    char *array = heap;
    memcpy(&array, statics + 0x8000, sizeof(array));
    memcpy(&array, array + 0xa90, sizeof(array));
    /* slots of the same array with other objects, which are in front of the right one */
    for (size_t i = 0; i < 8; i++) {
        char *owner = heap + 0x3e00000 + i * 0x2000;

        put(array + 0x200 + 8 * i, owner, sizeof(void *));
        put(owner + 0x10, address - 0xf00, sizeof(void *));
    }
    /* other variables */
    for (size_t i = 0; i < 1500; i++) {
        char *object = heap + 0x2400000 + i * 0x3000;

        put(statics + 8 * i, object, sizeof(void *));
        put(object + 8, object + 0x1100, sizeof(void *));
        put(object + 0x1108, object + 0x2200, sizeof(void *));
        put(object + 0x2210, address - 0xff0, sizeof(void *));
    }
    CHECK(find_in(getpid(), address, 0x1000, MAX_LEVEL, MAX_ROUTES, sizeof(void *)) == SM_POINTERS_OK);
    for (size_t i = 0; i < num_routes; i++)
        is_found = is_found || is_route(i, MAX_LEVEL, statics + 0x8000, 4, offsets);
    CHECK(is_found);
}

/* More locations than a level can keep. The good route has a smaller offset than the others. */
static void test_location_limit(void)
{
    const uint64_t offsets[] = { 0x20, 0x10 };
    char *address = heap + 0x1000, *object = heap + 0x3800000;
    size_t i;

    clear();
    for (i = 0x100000; i < 0x3000000; i += 8)
        put(heap + i, address - 0x18, 8);
    put(object + 0x20, address - 0x10, 8);
    put(statics, object, 8);
    CHECK(find_in(getpid(), address, 0x100, 3, 10, 8) == SM_POINTERS_OK);
    CHECK(num_routes == 1 && is_route(0, 3, statics, 2, offsets));
}

#if __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__ && UINTPTR_MAX > UINT32_MAX && defined(MAP_32BIT)
static void test_32bit(void)
{
    const uint64_t offsets[] = { 0x14, 4, 0xc };
    char *old_heap = heap;
    char *low = mmap(NULL, HEAP_BYTES, PROT_READ | PROT_WRITE,
                     MAP_PRIVATE | MAP_ANONYMOUS | MAP_32BIT, -1, 0);

    if (low == MAP_FAILED)
        return;
    heap = low;
    clear();
    char *address = build_route(statics + 4, 3, offsets, 4);
    CHECK(find_in(getpid(), address, 0x400, 4, MAX_ROUTES, 4) == SM_POINTERS_OK);
    CHECK(num_routes == 1 && is_route(0, 4, statics + 4, 3, offsets));
    munmap(low, HEAP_BYTES);
    heap = old_heap;
}
#endif

static void test_unreadable(void)
{
    const uint64_t offsets[] = { 0x10, 0x20 };
    char *address;

    clear();
    address = build_route(statics, 2, offsets, sizeof(void *));
    munmap(heap + (6 << 20), 1 << 20);
    CHECK(find(address, 0x400, 3) == SM_POINTERS_OK);
    CHECK(num_routes == 1 && is_route(0, 3, statics, 2, offsets));
    CHECK(mmap(heap + (6 << 20), 1 << 20, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED,
               -1, 0) != MAP_FAILED);
}

static void test_errors(void)
{
    clear();
    status.stop = 1;
    CHECK(find(heap, 0x400, 3) == SM_POINTERS_STOPPED && num_routes == 0);
    status.stop = 0;
    CHECK(find_in(-1, heap, 0x400, 3, 10, 8) == SM_POINTERS_NO_ACCESS);
    CHECK(find(heap, 0x400, 0) == SM_POINTERS_INVALID);
    CHECK(find(heap, 0x400, SM_POINTERS_MAX_LEVEL + 1) == SM_POINTERS_INVALID);
    CHECK(find_in(getpid(), heap, 0x400, 3, 10, 3) == SM_POINTERS_INVALID);
}

int main(void)
{
    heap = mmap(NULL, HEAP_BYTES, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    statics = mmap(NULL, STATIC_BYTES, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (heap == MAP_FAILED || statics == MAP_FAILED)
        return 99;

    test_levels();
    test_offset_limit();
    test_loop();
    test_several_routes();
    test_route_limit();
    test_shortcut();
    test_crowded();
    if (sizeof(void *) == 8)
        test_location_limit();
#if __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__ && UINTPTR_MAX > UINT32_MAX && defined(MAP_32BIT)
    test_32bit();
#endif
    test_unreadable();
    test_errors();

    if (errors == 0)
        printf("all tests passed\n");
    return errors != 0;
}
