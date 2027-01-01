#!/usr/bin/env python3
"""
    Test gui/pointerfinder.py with this process as the target
"""

import builtins
import ctypes
import os
import struct
import sys

builtins._ = lambda text: text
SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, os.path.join(SRC, 'gui'))

import pointerfinder
import target
from pointerfinder import Candidate

errors = 0

def check(name, condition, info=''):
    global errors
    if not condition:
        errors += 1
        print('FAILED: %s %s' % (name, info))

# the values that games show
for typestr, text, value, expected in (
        ('int32', '1500', '1500', True), ('int32', ' 1500 ', '1500', True), ('int32', '1,500', '1500', True),
        ('int32', '1.500.000', '1500000', True), ('int32', '1 500', '1500', True), ('int32', '-5', '-5', True),
        ('int32', '15,00', '1500', False), ('int32', '1500', '1501', False), ('int32', '', '0', False),
        ('int32', '5', None, False), ('uint8', '200', '200', True),
        ('float32', '99', '99.6', True), ('float32', '100', '99.6', True), ('float32', '98', '99.6', False),
        ('float32', '1.5', '1.4999998', True), ('float32', '1,5', '1.5', True), ('float32', '1.5', '1.7', False),
        ('float64', '1,500', '1500.0', True), ('float64', '1,500', '1.5', True), ('float32', '1', 'nan', False),
        ('string', 'Gold', 'Golden', True), ('string', '', 'x', False), ('string', 'x', 'y', False),
        ('bytearray', '0A ff', '0a ff', True), ('bytearray', '0a', '0a ff', False)):
    check('value', pointerfinder.is_same_value(typestr, text, value) == expected, (typestr, text, value))
for typestr, text, expected in (('int32', '1,500', True), ('int32', 'x', False), ('int32', '', False),
                                ('float32', '1,5', True), ('float32', '1.5.', False), ('string', 'x', True),
                                ('string', '', False), ('bytearray', '0a ff', True), ('bytearray', '0', False)):
    check('input', pointerfinder.is_valid_input(typestr, text) == expected, (typestr, text))

# the order of the offsets, and which candidate is the best
candidate = Candidate('game.dll+10', (0xb8, 0, 0x28))
check('offsets', candidate.get_offsets() == ['28', '0', 'B8'], candidate.get_offsets())
check('format', candidate.format() == '[[[game.dll+10]+B8]+0]+28', candidate.format())
best = [Candidate('a.exe+1', (8, 8)), Candidate('a.exe+1', (0x100,)), Candidate('a.exe+1', (0x100, 8)),
        Candidate('a.exe+1', (0xB8, 0, 0x60, 0x50, 0x10, 0x58, 0x1C)), Candidate('a.exe+1', (0x920, 0x160, 0x58, 0x1C)),
        Candidate('libc.so.6+1', (0,), True)]
check('rank', sorted(reversed(best), key=Candidate.get_rank) == best)
# the text that is saved with an entry
for i in (candidate, Candidate('My Game.exe+1A', (0,)), Candidate('"a, 12"+1', (1, 2))):
    saved = Candidate.from_text(i.to_text())
    check('saved', saved is not None and (saved.base, saved.steps) == (i.base, i.steps), i.to_text())
for text in ('', 'game.dll+10', 'game.dll, 8', 'game.dll+10, x', '[game.dll+10]+8, 8', 'game.dll+10, -8'):
    check('bad text', Candidate.from_text(text) is None, text)

# when to stop restarting the game
def finish(counts, restarts=0, instance=0):
    selection = pointerfinder.Selection([candidate] * counts[0], restarts, instance)
    results = []
    for number, count in enumerate(counts[1:], 1):
        selection.start_round()
        results.append(selection.finish_round([candidate] * count, number))
    return results, selection.restarts
for counts, expected in (((18102, 442, 9, 9), [False, False, True]), ((9, 1), [True]), ((9, 9, 9), [False, True]),
                         ((9, 9, 5, 1), [False, False, True]), ((1, 1), [True])):
    check('rounds', finish(counts) == (expected, len(expected)), (counts, finish(counts)))
# it is not known if the game was restarted since the candidates were saved
check('unknown instance', finish((9, 9, 9), 1, None) == ([False, True], 2), finish((9, 9, 9), 1, None))
check('same instance', finish((9, 9), 5, 1) == ([False], 5) and finish((9, 1), 0, 1) == ([False], 0))

for path, expected in (('/usr/lib/libc.so.6', True), ('/lib/x86_64-linux-gnu/libc.so.6', True),
                       ('/x/drive_c/windows/system32/user32.dll', True), ('/x/files/lib/wine/x86_64-unix/ntdll.so', True),
                       ('/home/x/steamapps/common/Game/GameAssembly.dll', False), ('/usr/bin/game', False),
                       ('/home/x/game/lib/libengine.so', False)):
    check('system path', pointerfinder.is_system_path(path) == expected, path)

# a search, from a variable of a library
try:
    from scanmem import Scanmem
    backend = Scanmem(os.path.join(os.environ.get('abs_top_builddir', SRC), '.libs', 'libscanmem.so.1'))
    static = ctypes.c_void_p.in_dll(ctypes.CDLL(None), 'obstack_alloc_failed_handler')
except (OSError, ValueError) as e:
    print('the search was skipped: %s' % (e,))
    sys.exit(1 if errors else 77)

process = target.Target(os.getpid())
size = process.pointer_size
memory = [ctypes.create_string_buffer(4096) for _i in range(4)]
starts = [ctypes.addressof(i) // 16 * 16 + 16 for i in memory]
steps = (0x20, 0x18, 0x56C)

def write(address, data):
    ctypes.memmove(address, data, len(data))

def write_pointer(address, value):
    write(address, value.to_bytes(size, sys.byteorder))

old_value = static.value
try:
    write_pointer(starts[0] + 0x20, starts[1])
    write_pointer(starts[1] + 0x18, starts[2])
    static.value = starts[0]
    address = starts[2] + 0x56C
    write(address, struct.pack('i', 1234))

    search = pointerfinder.Search(backend, os.getpid(), address)
    result, candidates = search._run(True) # run() finds something in Python itself first
    base = process.get_module_address(ctypes.addressof(static))
    found = [i for i in candidates if i.base == base and i.steps == steps]
    check('search', result == pointerfinder.OK and len(found) == 1, (result, [i.format() for i in candidates[:5]]))
    check('progress', search.get_progress() == 1)
    check('evaluate', process.evaluate(base, Candidate(base, steps).get_offsets()) == address)
    # an empty pointer leads nowhere, except for scripts
    write_pointer(starts[1] + 0x18, 0)
    for text, offsets in ((base, Candidate(base, steps).get_offsets()), (Candidate(base, steps).format(), [])):
        try:
            check('empty pointer', False, process.evaluate(text, offsets))
        except target.TargetError:
            pass
        check('empty pointer in a script', process.evaluate(text, offsets, allow_null=True) == 0x56C)
    write_pointer(starts[1] + 0x18, starts[2])
    check('run', pointerfinder.Search(backend, os.getpid(), address).run()[0] == pointerfinder.OK)

    search = pointerfinder.Search(backend, os.getpid(), address)
    search.stop()
    check('stop', search.run() == (pointerfinder.STOPPED, []))

    # a thorough search follows if everything depends on one pointer
    write_pointer(starts[1] + 0x28, starts[2])
    first, second = Candidate(base, steps), Candidate(base, (0x20, 0x28, 0x56C))
    def run(quick, thorough):
        search = pointerfinder.Search(backend, os.getpid(), address)
        search._run = lambda _with_system: thorough if search.is_thorough else (pointerfinder.OK, quick)
        return search.run() + (search.is_thorough,)
    OK = pointerfinder.OK
    check('widen', run([first], (OK, [second, first])) == (OK, [first, second], True))
    check('widen, nothing new', run([first], (OK, [])) == (OK, [first], True))
    check('widen, no memory', run([first], (pointerfinder.NO_MEMORY, [])) == (OK, [first], False))
    check('widen, stopped', run([first], (pointerfinder.STOPPED, [])) == (pointerfinder.STOPPED, [], True))
    check('two last pointers', run([first, second], (OK, [])) == (OK, [first, second], False))
    check('nothing found', run([], (OK, [first])) == (OK, [], False))

    # the object moves, and a wrong candidate leads to the old one
    write_pointer(starts[1] + 0x18, starts[3])
    write_pointer(starts[1] + 0x28, starts[2])
    write(starts[3] + 0x56C, struct.pack('i', 99))
    good, bad = Candidate(base, steps), Candidate(base, (0x20, 0x28, 0x56C))
    broken = Candidate('missing.dll+10', (0,))
    def is_match(expected):
        return lambda address: process.read(address, 4) == struct.pack('i', expected)
    both = [bad, broken, good]
    check('right value', pointerfinder.check_candidates(process, both, is_match(99)) == ([good], 1))
    check('wrong value', pointerfinder.check_candidates(process, both, is_match(5)) == ([], 0))
    write(starts[3] + 0x56C, struct.pack('i', 1234))
    check('two addresses', pointerfinder.check_candidates(process, both, is_match(1234)) == ([bad, good], 2))
finally:
    static.value = old_value

if errors == 0:
    print('all tests passed')
sys.exit(1 if errors else 0)
