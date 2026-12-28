TESTS = matchpack_test scanfilter_test session_test inject_test pointers_test sm_test.sh \
        x86asm_test.py cheattable_test.py ctlua_test.py library_test.py processlist_test.py \
        cheatlist_test.py pointerfinder_test.py gameinfo_test.py
EXTRA_DIST = sm_test.sh x86asm_test.py cheattable_test.py ctlua_test.py library_test.py processlist_test.py \
        cheatlist_test.py pointerfinder_test.py gameinfo_test.py
TEST_EXTENSIONS = .py
PY_LOG_COMPILER = python3 -B
check_PROGRAMS = memfake
# These link to the libraries. A plain `make` builds them too, such that they get
# the same CFLAGS, e.g. for a sanitizer, even if `make check` is run without them.
noinst_PROGRAMS = matchpack_test scanfilter_test session_test inject_test pointers_test

memfake_SOURCES = memfake.c
memfake_CFLAGS = -std=gnu99 -Wall

# This includes matchpack.c, because the library does not export its functions
matchpack_test_SOURCES = matchpack_test.c
matchpack_test_CFLAGS = -std=gnu99 -Wall
matchpack_test_CPPFLAGS = -I$(top_srcdir)
matchpack_test_LDADD = ../libutil.la $(LZ4_LIBS)

# This includes scanfilter.c for the same reason
scanfilter_test_SOURCES = scanfilter_test.c
scanfilter_test_CFLAGS = -std=gnu99 -Wall
scanfilter_test_CPPFLAGS = -I$(top_srcdir)
scanfilter_test_LDADD = ../libutil.la

session_test_SOURCES = session_test.c
session_test_CFLAGS = -std=gnu99 -Wall
session_test_CPPFLAGS = -I$(top_srcdir)
session_test_LDADD = ../libscanmem.la

inject_test_SOURCES = inject_test.c
inject_test_CFLAGS = -std=gnu99 -Wall -pthread
inject_test_CPPFLAGS = -I$(top_srcdir)
inject_test_LDADD = ../libscanmem.la

pointers_test_SOURCES = pointers_test.c
pointers_test_CFLAGS = -std=gnu99 -Wall
pointers_test_CPPFLAGS = -I$(top_srcdir)
pointers_test_LDADD = ../libscanmem.la
