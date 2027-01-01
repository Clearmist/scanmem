#!/usr/bin/env python3
"""
    Test how gui/cheatlist.py saves addresses, with this process as the target and without a window
"""

import builtins
import ctypes
import json
import os
import sys
import tempfile
import types

builtins._ = lambda text: text
SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, os.path.join(SRC, 'gui'))

try:
    import gi
    gi.require_version('Gtk', '3.0')
    import cheatlist
except (ImportError, ValueError) as e:
    print('skipped: %s' % (e,))
    sys.exit(77)
import disasm
import target
from cheattable import Entry, TableError, VALUE

errors = 0

def check(name, condition, info=''):
    global errors
    if not condition:
        errors += 1
        print('FAILED: %s %s' % (name, info))

for text, expected in (('game.exe+1A2B', True), ('My Game.exe+0', True), ('"game"+1A', True), ('libc.so.6+10', True),
                       ('game+1A', False), ('1A2B', False), ('[game.exe+1]+2', False), ('game.exe', False),
                       ('game.exe+gold', False), ('', False)):
    check('module address %r' % (text,), target.is_module_address(text) == expected)
for text, expected in (('2C', True), ('-10', True), ('0x8', True), ('', False), ('gold', False), ('1+2', False)):
    check('offset %r' % (text,), target.is_plain_offset(text) == expected)


# only what is needed to load and save rows
class FakeGameConqueror():
    def get_memory_type(self, typestr):
        return typestr

    def get_type_size(self, typestr, _value):
        return {'int32': 4, 'int64': 8}[typestr]

class FakeList(cheatlist.CheatList):
    def __init__(self, process):
        self.gc = FakeGameConqueror()
        self.target = process
        self.table = cheatlist.CheatTable()
        self.rows = []

    def add_entry(self, entry, parent=None, at_end=True):
        self.rows.append(entry)

    def _walk_rows(self):
        return ((None, entry) for entry in self.rows)

process = target.Target(os.getpid())
cheats = FakeList(process)

# a variable in a library, and memory that does not belong to a file
libc = ctypes.CDLL(None)
static = ctypes.addressof(ctypes.c_void_p.in_dll(libc, 'environ'))
heap = ctypes.create_string_buffer(1 << 20)
relative = cheats.add_address(static, 0, 'int64', 'static')
plain = cheats.add_address(ctypes.addressof(heap), 0, 'int64', 'heap')
check('static', target.is_module_address(relative.address) and process.evaluate(relative.address) == static,
      relative.address)
check('heap', plain.address == '%X' % (ctypes.addressof(heap),), plain.address)

# the size of a program includes variables that are not in its file
header = disasm.read_header('/proc/self/exe')
check('size of the program', header.image_size > 0, header)

# *(static + 0) + 8
pointer = Entry(VALUE, 'pointer', 'int64', relative.address)
pointer.offsets = ['8']
minutes = Entry(VALUE, 'Minutes', 'int32', 'GameAssembly.dll+5C586C8')
minutes.offsets = ['2C', '60', '90', '0', 'B8']
cheats.rows += [pointer, minutes]
check('pointer', cheats._resolve(pointer) == process.read_pointer(static) + 8)
# addresses near the pointer
for text, number, expected in (('2C', 4, '30'), ('8', -16, '-8'), ('-10', 0x10, '0'), ('- 0x10', 8, '-8'),
                               ('game.exe+1A', 6, 'game.exe+20'), ('"a-2"+0', 2, '"a-2"+2'), ('gold', 4, 'gold+4'),
                               ('gold-4', 2, 'gold-2'), ('[game.exe+1]', 8, '[game.exe+1]+8'),
                               ('gold+4*2', 1, 'gold+4*2+1'), ('(int)-2', 4, '(int)-2+4'), ('gold+0', 0, 'gold+0')):
    result = target.add_to_expression(text, number)
    check('%s and %d' % (text, number), result == expected, result)
address = process.evaluate(pointer.address, pointer.offsets)
base = target.BaseAddress(pointer.address, pointer.offsets, address, (address - 0x100, address + 0x100))
for distance in (0, 0x24, -0x24):
    near = cheats.add_address(address + distance, 0, 'int64', 'near', expression=base.move(address + distance))
    check('near pointer %d' % (distance,), near.address == pointer.address and len(near.offsets) == 1
          and cheats._resolve(near) == address + distance, near.offsets)
    row = cheats._save_row(near)
    loaded = cheats._load_row(row, 2)
    check('saved near pointer %d' % (distance,), row['offsets'] == near.offsets
          and cheats._resolve(loaded) == address + distance, row)
    cheats.rows.remove(near)
check('is near', base.is_near(address + 0xff) and not base.is_near(address + 0x100))
check('last offset', target.BaseAddress('a.exe+1', ['2C', '60'], 0x100, (0, 0x200)).move(0x104)
      == ('a.exe+1', ['30', '60']))
check('pointer text', target.format_pointer('a.exe+1', ['-8', '60']) == '[[a.exe+1]+60]-8')
check('unknown module', cheats._resolve(minutes) is None)

check('shown', [cheats._get_shown_address(i) for i in cheats.rows] ==
      [relative.address, '%x' % (plain.current_address,), 'P->%x' % (pointer.current_address,), 'P->??'],
      [cheats._get_shown_address(i) for i in cheats.rows])

check('simple', cheats._is_simple())
rows = [cheats._save_row(entry) for entry in cheats.rows]
check('saved pointer', rows[3]['address'] == 'GameAssembly.dll+5C586C8'
      and rows[3]['offsets'] == ['B8', '0', '90', '60', '2C'], rows[3])
check('no offsets', 'offsets' not in rows[0] and 'offsets' not in rows[1])
check('saved addresses', [i['address'] for i in rows[:2]] == [relative.address, '%x' % (plain.current_address,)])

with tempfile.TemporaryDirectory() as directory:
    path = os.path.join(directory, 'a.json')
    def load(rows):
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'metadata': {'version': 2}, 'cheats': rows}, f)
        return cheats._read_json(path)[0].entries
    loaded = load(rows)
    check('loaded', [(i.address, i.offsets) for i in loaded] == [(i.address, i.offsets) for i in cheats.rows])
    check('loaded addresses', [cheats._resolve(i) for i in loaded] == [cheats._resolve(i) for i in cheats.rows])
    for name, change in (('symbol', {'address': 'gold+4'}), ('text as offsets', {'offsets': '2C'}),
                         ('bad offset', {'offsets': ['gold']}), ('number as offset', {'offsets': [44]})):
        try:
            load([{**rows[0], **change}])
            check(name, False, 'no error')
        except TableError:
            pass

# the program and the version that a list is saved with after another process was selected
class FakeProcessList(FakeList):
    process = None

    def describe_process(self):
        return self.process and {'name': self.process, 'base_address': '1000'}

    def _changed(self, *_args):
        pass

    def on_process_changed(self):
        pass

    def reset_entries(self, entries):
        pass

    def select(self, name):
        self.process = name
        self.set_process(0)

    def get_saved(self):
        executable = self._get_executable_to_save()
        return executable['name'], self._get_version_to_save(executable)

for name, steps, expected in (
        ('deleted, then another process', ('delete', 'b.exe'), ('b.exe', ('2', 'gog'))),
        ('another process, then deleted', ('b.exe', 'delete'), ('b.exe', ('2', 'gog'))),
        ('deleted, then exited', ('delete', None), ('a.exe', ('1', 'steam'))),
        ('deleted, then exited and another process', ('delete', None, 'b.exe'), ('b.exe', ('2', 'gog'))),
        ('deleted, then restarted', ('delete', None, 'A.exe'), ('A.exe', ('1', 'steam'))),
        ('the file still exists', ('b.exe',), ('a.exe', ('1', 'steam')))):
    saved = FakeProcessList(None)
    saved.gc.game_info = types.SimpleNamespace(version='2', store='gog')
    saved.path = '/a.exe/a.json'
    saved._set_info({'executable': 'a.exe', 'base_address': '1000', 'version': '1', 'store': 'steam'})
    saved.process = 'a.exe'
    for step in steps:
        if step == 'delete':
            saved.file_moved(None)
        else:
            saved.select(step)
    check(name, saved.get_saved() == expected, saved.get_saved())

# attaching to another program while a file is open
YES, NO, CANCEL = (getattr(cheatlist.Gtk.ResponseType, i) for i in ('YES', 'NO', 'CANCEL'))
own_name = cheatlist.CheatList._get_process_name(cheatlist.processlist.Process(os.getpid()))
for name, path, executable, response, expected in (
        ('new list', 'a.json', 'a.exe', YES, ['ask', 'close', 'clear', 'attach']),
        ('keep list', 'a.json', 'a.exe', NO, ['ask', 'attach']),
        ('cancel', 'a.json', 'a.exe', CANCEL, ['ask']),
        ('same program', 'a.json', own_name.upper(), CANCEL, ['attach']),
        ('no file', None, 'a.exe', CANCEL, ['attach']),
        ('unknown program', 'a.json', '', CANCEL, ['attach'])):
    calls = []
    asking = FakeProcessList(None)
    asking.path = path
    asking._set_info({'executable': executable})
    asking._ask_for_new_list = lambda *_args, r=response: calls.append('ask') or r
    asking.close = lambda then: (calls.append('close'), then())
    asking.clear = lambda: calls.append('clear')
    asking.when_ready_for(os.getpid(), lambda: calls.append('attach'))
    check(name, calls == expected, calls)

# a script is marked as loading while it runs, also if it fails
class LoadingList(FakeList):
    def __init__(self):
        super().__init__(None)
        self._loading = set()
        self._enabled = []
        self.calls = []
        self.error = None

    def _update_spinners(self):
        return False

    def _show_children(self, entry):
        pass

    def _run_script(self, entry, value):
        self.calls.append((entry, value, entry in self._loading))
        self.set_active(entry, value, []) # ignored, the script is already loading
        if self.error is not None:
            raise self.error

for name, error, is_active in (('script', None, True), ('failed script', target.TargetError('no'), False)):
    loading = LoadingList()
    loading.error = error
    script = Entry(cheatlist.SCRIPT, 'script')
    child = Entry(cheatlist.SCRIPT, 'child')
    script.children = [child]
    script.options = {'moActivateChildrenAsWell'}
    messages = []
    loading.set_active(script, True, messages)
    check(name, script.is_active == child.is_active == is_active and len(messages) == (not is_active), messages)
    check(name + ' is loading', loading.calls == [(i, True, True) for i in ([script, child] if is_active else [script])],
          loading.calls)
    check(name + ' is not loading anymore', not loading._loading)

# all scripts are disabled when the program is closed, the last one first
class ClosingList(LoadingList):
    def __init__(self, is_dead=False):
        super().__init__()
        self.target = process
        self.gc.backend = types.SimpleNamespace(process_is_dead=lambda _pid: is_dead)
        self.gc.is_scanning = False
        self.gc.begin_work = self.gc.end_work = lambda: None
        self.treeview = types.SimpleNamespace(is_focus=lambda: False)

    def collect_entries(self):
        return self.rows

    def read_entry(self, entry):
        pass

    def _show_row(self, iter, entry):
        pass

    def show_errors(self, errors):
        self.calls.append('error')

    def _run_dialog(self, _dialog):
        self.calls.append('ask')

for name, error, is_dead, expected in (('disable', None, False, [1, 0, 'close']),
                                       ('disable fails', target.TargetError('no'), False, [1, 0, 'error', 'close']),
                                       ('process has exited', None, True, ['close'])):
    closing = ClosingList(is_dead)
    scripts = closing.rows = [Entry(cheatlist.SCRIPT, str(i)) for i in range(2)]
    for script in scripts:
        closing.set_active(script, True, [])
    check(name + ': enabled', closing.has_enabled_scripts() != is_dead)
    closing.calls.clear()
    closing.error = error
    loop = cheatlist.GLib.MainLoop()
    timeout = cheatlist.GLib.timeout_add_seconds(5, loop.quit)
    cheatlist.GLib.idle_add(closing.disable_scripts, lambda: (closing.calls.append('close'), loop.quit()))
    loop.run()
    cheatlist.GLib.source_remove(timeout)
    calls = [scripts.index(i[0]) if isinstance(i, tuple) else i for i in closing.calls]
    check(name, calls == expected, calls)

# settings that only turn something on or off
import xml.etree.ElementTree as ElementTree
from cheattable import DropDownList
class SwitchList(FakeList):
    def _set_value(self, entry, value):
        entry.value = value

    def _get_edited(self, _path):
        return [(None, entry) for entry in self.rows]

def make_setting(choices, address='bEnable', typestr='uint32', value='0'):
    entry = Entry(VALUE, 'setting', typestr, address)
    element = ElementTree.Element('DropDownList', {'DisplayValueAsItem': '1'})
    element.text = choices
    entry.drop_down = DropDownList(element)
    entry.value = value
    return entry

switches = SwitchList(None)
on_off = '0:Disabled\n1:Enabled\n'
for name, entry, is_switch in (('on and off', make_setting(on_off), True),
                               ('other choices', make_setting(on_off + '2:Auto'), False),
                               ('other values', make_setting('1:A\n2:B'), False),
                               ('plain address', make_setting(on_off, '1234'), False),
                               ('float', make_setting(on_off, typestr='float32'), False)):
    check('switch: ' + name, switches._is_switch(entry) == is_switch)
first, second, unknown = make_setting(on_off), make_setting(on_off, value='1'), make_setting(on_off, value=None)
switches.rows = [first, second, unknown]
switches.model = types.SimpleNamespace(get_iter=lambda path: path, get_value=lambda iter, _column: switches.rows[iter])
for clicked, expected in ((0, '1'), (1, '0')):
    switches._toggled_cb(None, clicked)
    check('toggled switch', [i.value for i in switches.rows] == [expected, expected, None])
    check('checkbox of a switch', [switches._get_row(i)[0] for i in switches.rows] == [expected == '1'] * 2 + [False])
    check('value of a switch', switches._get_row(first)[4] == '')
    check('text for Lua', switches.get_shown_value(first) == ('Enabled' if expected == '1' else 'Disabled'))
check('a switch is not locked', not any(i.is_active for i in switches.rows))
check('value of a script', switches._get_row(Entry(cheatlist.SCRIPT, 'script'))[4] == '<script>')

pointer.offsets = ['gold']
check('symbols need a table', not cheats._is_simple())

print('%d errors' % (errors,))
sys.exit(errors > 0)
