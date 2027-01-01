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
from unittest import mock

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
for text, expected in (('1a2b', '1A2B'), ('0xab', '0xAB'), ('d3d11.dll+5f4', 'd3d11.dll+5F4'), ('playerBase', 'playerBase'),
                       ('[bad cafe.exe+a]+c', '[bad cafe.exe+A]+C'), ('"bad', '"bad'), ('', ''), (' a + b ', ' A + B ')):
    check('upper case of %r' % (text,), target.upper_numbers(text) == expected, target.upper_numbers(text))
for text, expected in (('game.dll+1a', False), ('game.dll+', False), ('game.dll+0x', False), ('game.dll+1g', True),
                       ('game.dll+%', True), ('[game.dll+1a]+gold', False), ('gold+base', False)):
    check('bad module offset %r' % (text,), target.has_bad_module_offset(text) == expected)

# typing in the inputs for an address, this needs a display
if cheatlist.Gtk.init_check()[0]:
    Gtk = cheatlist.Gtk
    def make_form(address='', offsets=''):
        return cheatlist.AddressForm(types.SimpleNamespace(target=None), Gtk.Entry(text=address),
                                     Gtk.Entry(text=offsets), Gtk.Label(), Gtk.Label())
    def type_text(entry, text):
        for char in text:
            entry.emit('insert-at-cursor', char)
    for text, expected in (('gameassembly.dll+5f4g8', 'gameassembly.dll+5F48'), ('d3d11.dll+a', 'd3d11.dll+A'),
                           ('beefy', 'beefy'), ('7f3a', '7F3A')):
        form = make_form()
        type_text(form.address_input, text)
        check('typed address %r' % (text,), form.address_input.get_text() == expected, form.address_input.get_text())
        check('cursor after %r' % (text,), form.address_input.get_position() == len(expected))
    form = make_form('game.dll+12')
    form.address_input.set_position(10)
    type_text(form.address_input, 'azb')
    check('typed in the middle', (form.address_input.get_text(), form.address_input.get_position()) ==
          ('game.dll+1AB2', 12), form.address_input.get_text())
    form.address_input.emit('backspace')
    check('deleted in the middle', (form.address_input.get_text(), form.address_input.get_position()) ==
          ('game.dll+1A2', 11), form.address_input.get_text())
    form = make_form()
    type_text(form.offsets_input, 'a90, 3%0;8, -1c, beefOffset, gold+a')
    check('typed offsets', form.offsets_input.get_text() == 'A90, 308, -1C, beefOffset, gold+A',
          form.offsets_input.get_text())
    check('cursor after offsets', form.offsets_input.get_position() == len(form.offsets_input.get_text()))
    form.offsets_input.set_text('0x1c, 0xa')
    check('pasted offsets', form.offsets_input.get_text() == '0x1C, 0xA', form.offsets_input.get_text())
    form = make_form('1a', 'gold, 1c')
    check('the initial text is kept', form.get_input() == ('1a', ['1c', 'gold']), form.get_input())
else:
    print('no display, the inputs are not tested')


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
        self._removed = []

    def add_entry(self, entry, parent=None, position=-1):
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

# the range and the type for a scan near some entries
address, other = plain.current_address, pointer.current_address
check('near', cheats._get_range_near([plain], 0x100) == (address - 0x100, address + 0x107))
check('near several', cheats._get_range_near([pointer, minutes, Entry('group', 'a'), plain], 0x10)
      == (min(address, other) - 0x10, max(address, other) + 0x17))
check('near zero', cheats._get_range_near([Entry(VALUE, 'low', 'int32', '10')], 0x100) == (0, 0x113))
check('near nothing', cheats._get_range_near([minutes, Entry('group', 'a')], 0x100) is None)
check('same type', cheats._get_common_scan_type([plain, pointer, Entry('group', 'a')]) == 'int64')
check('unsigned type', cheats._get_common_scan_type([minutes, Entry(VALUE, 'a', 'uint32', '10')]) == 'int32')
check('different types', cheats._get_common_scan_type([plain, minutes]) is None)

check('simple', all(map(cheats._is_simple, cheats.rows)))
rows = [cheats._save_row(entry) for entry in cheats.rows]
check('saved pointer', rows[3]['address'] == 'GameAssembly.dll+5C586C8'
      and rows[3]['offsets'] == ['B8', '0', '90', '60', '2C'], rows[3])
check('no candidates', not any('candidates' in i for i in rows))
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

# removed rows come back to their old place
for old, current, expected in (('abc', 'ac', 1), ('abc', 'bc', 0), ('abc', 'xac', 2), ('abc', 'ca', 2), ('abc', 'xc', 1),
                               ('abc', 'xy', 0), ('abc', '', 0)):
    item = 'a' if current == 'bc' else 'b'
    result = cheatlist.find_old_position(item, list(old), list(current))
    check('old position of %s from %s in %s' % (item, old, current), result == expected, result)

class RemovingList(cheatlist.CheatList):
    def __init__(self):
        self.gc = FakeGameConqueror()
        self.target = None
        self.table = cheatlist.CheatTable()
        self.model = cheatlist.Gtk.TreeStore(bool, str, str, str, str, str, object)
        self.treeview = mock.MagicMock()
        self._locked, self._enabled, self._removed, self._editors = {}, [], [], {}
        self._loading = set()
        self._pending_symbols = []
        self._forget_other_program = self.on_process_changed = lambda: None

    def _get_selected(self):
        return [(iter, entry) for iter, entry in self._walk_rows() if entry.description in self.selected]

    def remove(self, names):
        self.selected = names
        self.remove_selected()

    def describe(self, entries=None):
        return ''.join(entry.description + ('(%s)' % (self.describe(entry.children),) if entry.children else '')
                       for entry in (self.collect_entries() if entries is None else entries))

def make_removing_list():
    removing = RemovingList()
    rows = {name: Entry(VALUE, name, 'int32', '10') for name in 'abcdef'}
    rows['c'].children = [rows['d'], rows['e']]
    for name in 'abcf':
        removing.add_entry(rows[name])
    return removing, rows

for steps, left in ((['b'], 'ac(de)f'), (['d'], 'abc(e)f'), (['c'], 'abf'), (['cd'], 'abf'), (['abcdef'], ''),
                    (['d', 'c', 'af'], 'b'), (['ab', 'e', 'd'], 'cf')):
    removing, rows = make_removing_list()
    for names in steps:
        removing.remove(names)
    check('removed %s' % (steps,), removing.describe() == left, removing.describe())
    for _names in steps:
        removing.undo_remove()
    check('undo of %s' % (steps,), removing.describe() == 'abc(de)f', removing.describe())
    removing.undo_remove() # there is nothing left
    check('no more undo of %s' % (steps,), removing.describe() == 'abc(de)f', removing.describe())

removing, rows = make_removing_list()
removing.remove('b')
removing.add_entry(Entry(VALUE, 'x', 'int32', '10'), position=0)
removing.undo_remove()
check('undo after adding a row', removing.describe() == 'xabc(de)f', removing.describe())

# locked values are locked again, but not in another process
for is_same_process in (True, False):
    removing, rows = make_removing_list()
    rows['d'].value = '1'
    removing.set_active(rows['d'], True, [])
    removing.remove('c')
    check('removed values are not locked', not removing._locked)
    if not is_same_process:
        removing.set_process(0)
    removing.undo_remove()
    check('locked again: %s' % (is_same_process,), list(removing._locked.values()) ==
          ([rows['d']] if is_same_process else []) and rows['d'].is_active == is_same_process)

# Ctrl+C only copies if the focus is on an address
removing, rows = make_removing_list()
removing.address_column = object()
rows['b'].current_address = 0x1a2b
copied = []
removing._copy_address_of = copied.append
for name, path, column, is_handled, expected in (
        ('address', 1, removing.address_column, True, [rows['b']]), ('other column', 1, object(), False, []),
        ('unreadable address', 0, removing.address_column, True, []), ('no focus', None, None, False, [])):
    copied.clear()
    removing.treeview.get_cursor.return_value = (None if path is None else cheatlist.Gtk.TreePath(path), column)
    check('copy with %s' % (name,), removing.copy_focused_address() == is_handled and copied == expected, copied)

# scripts that were left enabled keep their order
removing, rows = make_removing_list()
for name in 'bac':
    rows[name].kind, rows[name].is_active = cheatlist.SCRIPT, True
    removing._enabled.append(rows[name])
removing.remove('a')
check('removed script', removing._enabled == [rows['b'], rows['c']])
removing.undo_remove()
check('order of the scripts', removing._enabled == [rows['b'], rows['a'], rows['c']])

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
check('symbols need the new format', not cheats._is_simple(pointer))

# the format of a file always fits its extension, also with the contents of a cheat table
import library
TABLE = '''<?xml version="1.0" encoding="utf-8"?>
<CheatTable CheatEngineTableVersion="45"><CheatEntries>
<CheatEntry><ID>7</ID><Description>"Script"</Description><Options moHideChildren="1"/><Color>0000FF</Color>
<VariableType>Auto Assembler Script</VariableType>
<AssemblerScript Async="1">[ENABLE]
{$lua}
print("&lt;a&gt;")
[DISABLE]
</AssemblerScript><CheatEntries>
<CheatEntry><ID>8</ID><Description>"Setting"</Description><DropDownList DisplayValueAsItem="1">0:Off
1:On
</DropDownList><ShowAsSigned>0</ShowAsSigned><VariableType>4 Bytes</VariableType><Address>gold+4</Address></CheatEntry>
<CheatEntry><ID>9</ID><Description>"Pointer"</Description><VariableType>Pointer</VariableType><Address>+10</Address>
<Offsets><Offset>gold</Offset><Offset Interpretable="1">8</Offset></Offsets></CheatEntry>
</CheatEntries></CheatEntry>
<CheatEntry><ID>10</ID><Description>"Group"</Description><GroupHeader>1</GroupHeader><Address>1000</Address></CheatEntry>
<CheatEntry><ID>11</ID><Description>"Text"</Description><VariableType>String</VariableType><Length>5</Length>
<Unicode>1</Unicode><ZeroTerminate>1</ZeroTerminate><Address>1000</Address>
<Hotkeys><Hotkey><Action>Toggle</Action><Keys><Key>17</Key></Keys></Hotkey></Hotkeys></CheatEntry>
<CheatEntry><ID>12</ID><Description>"Bits"</Description><VariableType>Binary</VariableType><BitStart>3</BitStart>
<Address>game.exe+10</Address></CheatEntry>
</CheatEntries>
<UserdefinedSymbols><SymbolEntry><Name>base</Name><Address>game.exe+20</Address></SymbolEntry></UserdefinedSymbols>
<Forms><Form1 Class="TCEForm">abc</Form1></Forms><LuaScript>x = 1
y = "&lt;"</LuaScript></CheatTable>'''

class SavingList(FakeProcessList):
    def __init__(self, files):
        super().__init__(None)
        self.gc.get_type_size = lambda typestr, value: {'int32': 4, 'uint32': 4, 'uint64': 8, 'int64': 8,
                                                        'string': len(value)}.get(typestr)
        self.gc.game_info = types.SimpleNamespace(version='', store='')
        self.library = files
        self.path = None
        self._pending_symbols = []
        self.on_file_changed = lambda *_args: None
        self._set_saved = self.run_table_lua = lambda: None
        self.show_error = lambda text: check('no error', False, text)
        self.has_changes = lambda: True
        self._set_info({})

    def collect_entries(self):
        return self.rows

    def open(self, path):
        table, info = self._read_file(path)
        self.rows, self.table, self.path = list(table.entries), table, path
        self._set_info(info)

def read_file(path):
    with open(path, 'rb') as f:
        return f.read()

def describe(data):
    def simplify(element):
        if element.tag == 'Offsets':
            return element.tag, [(i.text, sorted(i.attrib)) for i in element]
        children = list(map(simplify, element))
        return (element.tag, sorted(element.attrib.items()), (element.text or '').strip(),
                children if element.tag == 'CheatEntries' else sorted(children, key=repr))
    # what is only written in more detail
    root = ElementTree.fromstring(data)
    for entry in root.iter('CheatEntry'):
        for name in ('GroupHeader', 'ShowAsSigned'):
            child = entry.find(name)
            if child is not None and child.text == '0':
                entry.remove(child)
    info = root.find('GameConqueror')
    if info is not None:
        root.remove(info)
    return simplify(root)

with tempfile.TemporaryDirectory() as directory:
    files = library.Library(os.path.join(directory, 'library'))
    json_path, table_path = [os.path.join(files.root, name) for name in ('a.json', 'b.ct')]
    simple_rows = [{'description': 'a', 'address': '10', 'type': 'int32', 'value': 1, 'notes': ''}]
    files.write(json_path, json.dumps({'metadata': {'version': 2, 'note': 'n'}, 'cheats': simple_rows}).encode())
    files.write(table_path, TABLE.encode())
    saving = SavingList(files)
    saving.open(json_path)
    saving.add_file(table_path)
    check('saved with a table', saving.save() and saving.path == json_path and sorted(files.list_files()) ==
          [json_path, table_path])
    data = json.loads(read_file(json_path))
    script = data['cheats'][1]
    check('script in JSON', data['metadata']['version'] == 3 and script['type'] == 'script' and
          script['script'].startswith('[ENABLE]\n{$lua}\nprint("<a>")') and data['lua'] == 'x = 1\ny = "<"' and
          data['symbols'] == [{'name': 'base', 'address': 'game.exe+20'}], data)
    check('no XML in JSON', b'<Cheat' not in read_file(json_path))
    check('cheats are counted', library.FileInfo(json_path).cheats == 5, library.FileInfo(json_path).cheats)
    again = SavingList(files)
    again.open(json_path)
    entry = again.rows[1]
    check('script from JSON', entry.kind == cheatlist.SCRIPT and entry.color == '#ff0000' and
          entry.options == {'moHideChildren'} and entry.id == '7' and
          entry.children[0].drop_down.items == [('0', 'Off'), ('1', 'On')] and
          [(i.address, i.offsets) for i in entry.children] == [('gold+4', []), ('+10', ['gold', '8'])] and
          entry.children[1].is_hex and [i.is_supported for i in again.rows[2:]] == [True, False, False], vars(entry))
    again.save()
    for data in (read_file(json_path), json.dumps(json.loads(read_file(json_path)), indent=2).encode()):
        check('saved again', json.loads(data)['cheats'][1] == script, (json.loads(data)['cheats'][1], script))

    # without the contents of the table
    saving.rows = saving.rows[:1]
    saving.table.lua = ''
    check('removed again', saving.save() and saving.path == json_path)
    data = json.loads(read_file(json_path))
    check('only the address is left', [i['description'] for i in data['cheats']] == ['a'] and 'lua' not in data, data)

    # nothing is lost
    as_json = os.path.join(directory, 'converted.json')
    files.export(table_path, as_json, again.convert_file(table_path, True))
    back = again.convert_file(as_json, False)
    check('converted to JSON and back', describe(back) == describe(TABLE), back.decode())

    # the other pointers that may lead to a value
    entry = Entry(VALUE, 'a', 'int32', 'game.exe+10')
    entry.offsets, entry.candidates, entry.restarts = ['8'], ['game.exe+10, 8', 'game.exe+20, 0, 8'], 2
    def get_candidates(path):
        found = saving._read_file(path)[0].entries[0]
        return found.candidates, found.restarts, found.get_extras()
    for path in (json_path, table_path):
        saving.path, saving.rows, saving.table = path, [entry], cheatlist.CheatTable()
        check('candidates', saving.save() and get_candidates(path) == (entry.candidates, 2, []), read_file(path))
        before = read_file(path)
        for extension in ('.ct', '.json'):
            other = os.path.join(directory, 'other' + extension)
            is_same = path.endswith(extension)
            files.export(path, other, None if is_same else again.convert_file(path, path == table_path))
            exported = saving._read_file(other)[0].entries[0]
            check('candidates are not exported', get_candidates(other) == ([], 0, []) and
                  b'andidates' not in read_file(other), read_file(other))
            check('the pointer is exported', (exported.address, exported.offsets) == ('game.exe+10', ['8']))
        check('the exported file is not changed', read_file(path) == before)
    entry.candidates = []
    check('candidates are removed', saving.save() and get_candidates(table_path)[0] == [] and
          b'Candidates' not in read_file(table_path))

    # XML with the wrong extension, as it was saved by mistake
    files.write(json_path, TABLE.encode())
    saving.open(json_path)
    check('repaired', saving.save() and json.loads(read_file(json_path))['lua'] == 'x = 1\ny = "<"')

    # other paths
    for name, path, has_table, expected in (('new list', None, False, True), ('new list with a table', None, True, False),
                                            ('table', table_path, False, False)):
        saving.path = path
        saving.table = cheatlist.CheatTable.load(table_path) if has_table else cheatlist.CheatTable()
        saving.rows = [Entry(cheatlist.SCRIPT, 'script')]
        new_path, is_json = saving._get_path_to_save(None, '')
        check('format of a ' + name, is_json == expected and new_path.endswith('.json' if expected else '.ct'), new_path)

    def check_bad(name, change, **contents):
        files.write(json_path, json.dumps({'metadata': {'version': 3}, 'cheats': [{**simple_rows[0], **change}],
                                           **contents}).encode())
        try:
            saving._read_json(json_path)
            check(name, False, 'no error')
        except TableError:
            pass
    check_bad('no script', {'type': 'script'})
    check_bad('unknown type', {'type': 'Binary'})
    check_bad('bad children', {'cheats': 1})
    check_bad('bad symbols', {}, symbols=['a'])
    for extras in (1, [1], [{}], [{'name': 'a b'}], [{'name': 'a', 'text': 1}], [{'name': 'a', 'attributes': {'x': 1}}]):
        check_bad('bad extras %r' % (extras,), {'cheat_engine': extras})
        check_bad('bad extras of the file %r' % (extras,), {}, cheat_engine=extras)

print('%d errors' % (errors,))
sys.exit(errors > 0)
