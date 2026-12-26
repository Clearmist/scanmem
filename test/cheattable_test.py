#!/usr/bin/env python3
"""
    Test gui/cheattable.py, gui/autoasm.py and gui/target.py without another process
"""

import builtins
import glob
import os
import struct
import sys
import tempfile

builtins._ = lambda text: text
SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, os.path.join(SRC, 'gui'))

import autoasm
import cheattable
import target

errors = 0

def check(name, condition, info=''):
    global errors
    if not condition:
        errors += 1
        print('FAILED:', name, info)

def check_error(name, function, exception, text=''):
    try:
        function()
    except exception as e:
        check(name, text in str(e), str(e))
    else:
        check(name, False, 'no error')


# Address expressions

MEMORY = {0x1000: 0x2000, 0x2010: 0x3000, 0x3008: 0x4000}
NAMES = {'game.exe': 0x400000, 'my game-1.dll': 0x500000, 'gold': 0x1000}

def get_name(name):
    if name.lower() not in NAMES:
        raise target.TargetError('unknown ' + name)
    return NAMES[name.lower()]

def read_pointer(address):
    if address not in MEMORY:
        raise target.TargetError('bad pointer')
    return MEMORY[address]

parser = target.ExpressionParser(get_name, read_pointer)
for text, expected in (('1A2B', 0x1a2b), ('0x10+$10', 0x20), ('#16', 16), ('Game.exe+10', 0x400010),
                       ('"my game-1.dll"+8', 0x500008), ('my game-1.dll+8', 0x500008), ('[gold]+18', 0x2018),
                       ('[[gold]+10]+4*2', 0x3008), ('gold-10', 0xff0), ('(int)20', 20),
                       ('(float)1.0', 0x3f800000), ('2*(3+1)', 8), ('-1+2', 1)):
    try:
        check(text, parser.evaluate(text) == expected, parser.evaluate(text))
    except target.TargetError as e:
        check(text, False, str(e))
for text in ('', '[gold', 'gold]', '1+', 'nothing', '[1]', '1 2', '(1', '%', '[' * 1000):
    check_error(text[:10], lambda t=text: parser.evaluate(t), target.TargetError)

# Patterns

for text, data, expected in (('48 8B ?? 05', b'\0\x48\x8b\xff\x05', 1), ('488b*05', None, None), ('4? 8B', b'\x4f\x8b', 0),
                             ('?B', b'\x01\x5b', 1), ('5D 5B 2D', b'\x5d\x5b\x2d', 0), ('01 * 02', b'\1\n\2', 0),
                             ('01', b'\2', None)):
    if data is None:
        check_error(text, lambda t=text: target.Pattern(t), target.TargetError)
    else:
        check(text, target.Pattern(text).find(data) == expected, target.Pattern(text).find(data))


# Scripts, on a piece of memory

class FakeTarget(target.Target):
    BASE = 0x140000000
    def __init__(self):
        super().__init__(os.getpid())
        self.is_64bit = True
        self.pointer_size = 8
        self.code = bytearray(b'\xcc' * 0x1000)
        self.code[0x100:0x108] = bytes.fromhex('01D0894318909090')
        self.allocated = {}
        self.patches = 0
    def refresh(self):
        super().refresh()
        self.is_64bit = True
        self.pointer_size = 8
    def _find(self, address, size):
        for start, data in [(self.BASE, self.code)] + list(self.allocated.items()):
            if start <= address and address + size <= start + len(data):
                return data, address - start
        return None, 0
    def read(self, address, size):
        data, offset = self._find(address, size)
        return None if data is None else bytes(data[offset:offset + size])
    def get_name(self, name):
        if name.lower() == 'game.exe':
            return self.BASE
        if name.lower() in self.symbols:
            return self.symbols[name.lower()][1]
        raise target.TargetError('Unknown name: ' + name)
    def get_module_range(self, name):
        if name.lower() != 'game.exe':
            raise target.TargetError('no module')
        return self.BASE, self.BASE + len(self.code)
    def find_patterns(self, patterns, start=0, end=0):
        found = [pattern.find(bytes(self.code)) for pattern in patterns]
        return [None if i is None else self.BASE + i for i in found]
    def alloc(self, size, near=0, prot=0):
        address = 0x140100000 + 0x10000 * len(self.allocated)
        self.allocated[address] = bytearray(size)
        return address
    def free(self, address, size):
        del self.allocated[address]
    def protect(self, address, size, prot):
        pass
    def patch(self, blocks):
        self.patches += 1
        for address, new in blocks:
            data, offset = self._find(address, len(new))
            data[offset:offset + len(new)] = new

SCRIPT = '''{ comment }
define(BYTES,01 D0 89 43 18)
[ENABLE]
aobscanmodule(INJECT,game.exe,01 D0 89 43 18 90) // comment
alloc(newmem,$1000,INJECT)
label(code return factor)
registersymbol(INJECT factor)
newmem:
code:
  add eax,edx
  mov [rbx+18],eax
  jmp return
factor:
  dd (float)2.5
INJECT:
  jmp newmem
return:
[DISABLE]
INJECT:
  db BYTES
unregistersymbol(*)
dealloc(*)
'''
fake = FakeTarget()
original = bytes(fake.code)
assembler = autoasm.AutoAssembler(fake)
autoasm.check_script(SCRIPT)
state = assembler.enable(SCRIPT)
memory = list(fake.allocated)[0]
check('jump to the new code', fake.code[0x100:0x108] ==
      b'\xe9' + struct.pack('<i', memory - (FakeTarget.BASE + 0x105)) + b'\x90\x90\x90', fake.code[0x100:0x108].hex())
check('new code', fake.read(memory, 5) == bytes.fromhex('01D0894318'))
check('symbols', set(fake.symbols) == {'inject', 'factor'})
check('value', fake.read(fake.symbols['factor'][1], 4) == struct.pack('<f', 2.5))
check_error('enable twice', lambda: assembler.enable(SCRIPT), autoasm.ScriptError, 'INJECT')
check('nothing left after the error', len(fake.allocated) == 1)
assembler.disable(SCRIPT, state)
check('restored', bytes(fake.code) == original and not fake.symbols and not fake.allocated)

def enable(code):
    return lambda: assembler.enable('[ENABLE]\n' + code + '\n[DISABLE]\n')

for name, code, text in (
        ('refused', 'createthread(0)', 'createthread'), ('file', 'include(/etc/passwd)', 'include'),
        ('binary', 'loadbinary(game.exe,/etc/passwd)', 'loadbinary'), ('library', 'loadlibrary(x.dll)', 'loadlibrary'),
        ('C code', '{$c}\nint x;', '{$c}'), ('unknown instruction', 'game.exe:\n  movv eax,1', 'Line 3'),
        ('unknown name', 'game.exe:\n  jmp nowhere', 'nowhere'), ('no address', '  nop', 'Line 2'),
        ('not mapped', '10:\n  nop', '10'), ('missing label', 'label(x)', 'x'),
        ('small memory', 'alloc(m,2)\nm:\n  mov rax,1234567890AB', 'm'),
        ('assert', 'assert(game.exe,90)', 'game.exe'), ('bad size', 'alloc(m,-1)', '-1'),
        ('huge', 'alloc(m,#99999999999999)', ''),
        ('code before an error', 'game.exe+100:\n  nop\ngame.exe+200:\n  bad', 'Line 5')):
    before = fake.patches
    check_error(name, enable(code), target.TargetError, text)
    check(name + ' changed nothing', fake.patches == before and not fake.allocated and bytes(fake.code) == original)
check_error('no sections', lambda: assembler.enable('nop'), target.TargetError)
check_error('name of the other section', lambda: autoasm.check_script(SCRIPT.replace('registersymbol(INJECT ', 'registersymbol(')),
            autoasm.ScriptError, 'inject')

# Other directives in Lua code are only a part of its texts
LUA_SCRIPT = '''{$lua}
local code = [[
{$TRY}
nop
{$EXCEPT}
]]
[ENABLE]
bad()
{$asm}
game.exe+100:
  nop
[DISABLE]
'''
codes = []
lua_assembler = autoasm.AutoAssembler(fake, lambda code, is_check: codes.append(code))
lua_assembler.enable(LUA_SCRIPT)
check('directives in Lua', codes == ['local code = [[\n{$TRY}\nnop\n{$EXCEPT}\n]]\nbad()'], codes)
fake.code[:] = original

def fail_in_lua(_code, _is_check):
    error = target.TargetError('bad')
    error.unsupported = ('bad',)
    error.line = 6
    raise error

for name, function, expected in (
        ('directive', lambda: assembler.enable('[ENABLE]\n{$TRY}\n[DISABLE]'), (('{$TRY}',), 2)),
        ('command', lambda: assembler.enable('[ENABLE]\ncreatethread(0)\n[DISABLE]'), (('createthread',), 2)),
        ('Lua', lambda: autoasm.AutoAssembler(fake, fail_in_lua).enable(LUA_SCRIPT), (('bad',), 8))):
    try:
        function()
        check('unsupported ' + name, False)
    except autoasm.ScriptError as e:
        check('unsupported ' + name, (e.unsupported, e.line) == expected, (e.unsupported, e.line))
check('is_script', autoasm.is_script(SCRIPT) and not autoasm.is_script('nop'))


# Files

TABLE = '''<?xml version="1.0" encoding="utf-8"?>
<CheatTable CheatEngineTableVersion="45">
  <CheatEntries>
    <CheatEntry>
      <ID>3</ID>
      <Description>"Script &lt;1&gt;"</Description>
      <Options moHideChildren="1"/>
      <Color>0000FF</Color>
      <VariableType>Auto Assembler Script</VariableType>
      <AssemblerScript>[ENABLE]
[DISABLE]
</AssemblerScript>
      <Hotkeys><Hotkey><Action>Toggle Activation</Action><Keys><Key>112</Key></Keys></Hotkey></Hotkeys>
      <CheatEntries>
        <CheatEntry>
          <ID>4</ID>
          <Description>"Pointer"</Description>
          <DropDownList ReadOnly="1" DescriptionOnly="1" DisplayValueAsItem="1">0:Off
1:On
</DropDownList>
          <ShowAsSigned>1</ShowAsSigned>
          <VariableType>4 Bytes</VariableType>
          <Address>game.exe+10</Address>
          <Offsets><Offset>18</Offset><Offset>8</Offset></Offsets>
        </CheatEntry>
        <CheatEntry>
          <ID>4</ID>
          <Description>"Custom"</Description>
          <VariableType>Custom</VariableType>
          <CustomType>Big endian</CustomType>
          <Address>10</Address>
        </CheatEntry>
      </CheatEntries>
    </CheatEntry>
    <CheatEntry><ID>0</ID><Description>"Group"</Description><GroupHeader>1</GroupHeader></CheatEntry>
  </CheatEntries>
  <Forms><Form1 Class="TCEForm">abc</Form1></Forms>
  <UserdefinedSymbols><SymbolEntry><Name>base</Name><Address>game.exe+5</Address></SymbolEntry></UserdefinedSymbols>
  <LuaScript>x = 1 &lt; 2</LuaScript>
  <Signature>1234</Signature>
</CheatTable>
'''

def describe(table):
    return [(e.kind, e.description, e.typestr, e.is_supported, e.address, e.offsets, e.script, e.color, e.options, e.length,
             e.drop_down and e.drop_down.items) for entry in table.entries for e in entry.walk()]

with tempfile.TemporaryDirectory() as directory:
    path = os.path.join(directory, 'a.ct')
    copy = os.path.join(directory, 'b.ct')
    def load(text):
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)
        return cheattable.CheatTable.load(path)

    table = load(TABLE)
    script, pointer, custom, group = [e for entry in table.entries for e in entry.walk()]
    check('script', script.kind == cheattable.SCRIPT and script.description == 'Script <1>' and script.color == '#ff0000')
    check('pointer', pointer.typestr == 'int32' and pointer.offsets == ['18', '8'] and pointer.address == 'game.exe+10')
    check('list', pointer.drop_down.find_description('1') == 'On' and pointer.drop_down.find_value('Off') == '0')
    check('custom', not custom.is_supported and custom.typestr == 'Custom')
    check('group', group.kind == cheattable.GROUP)
    check('symbols', table.symbols == [('base', 'game.exe+5')] and table.lua == 'x = 1 < 2')
    table.save(copy)
    again = cheattable.CheatTable.load(copy)
    check('the same after saving', describe(again) == describe(table), describe(again))
    with open(copy, encoding='utf-8') as f:
        saved = f.read()
    check('unknown parts are kept', all(i in saved for i in ('<Key>112</Key>', 'Big endian', 'Form1', 'base')), saved)
    check('the signature is not', 'Signature' not in saved)
    ids = [e.id for entry in again.entries for e in entry.walk()]
    check('numbers are unique', len(set(ids)) == 4 and ids[0] == '3', ids)

    pointer.typestr = 'float32'
    pointer.offsets = ['20']
    pointer.address = 'gold'
    new = cheattable.Entry(cheattable.VALUE, 'new', 'string', '1234', 12)
    table.entries.append(new)
    os.chmod(copy, 0o640)
    table.save(copy)
    check('permissions', os.stat(copy).st_mode & 0o777 == 0o640)
    check('no other files', sorted(os.listdir(directory)) == ['a.ct', 'b.ct'], os.listdir(directory))
    check('changes are saved', describe(cheattable.CheatTable.load(copy)) == describe(table))

    for name, text in (('empty', ''), ('not xml', '{}'), ('other xml', '<a/>'), ('cut off', TABLE[:900]),
                       ('entities', '<!DOCTYPE a [<!ENTITY b "c">]><CheatTable/>'),
                       ('nesting', '<CheatTable>' + '<CheatEntries><CheatEntry>' * 500 +
                        '</CheatEntry></CheatEntries>' * 500 + '</CheatTable>')):
        check_error(name, lambda t=text: load(t), cheattable.TableError)

    # The table that this feature was written for, it is not a part of the source code
    for reference in glob.glob(os.path.join(SRC, 'reference', '*.ct')):
        table = cheattable.CheatTable.load(reference)
        table.save(copy)
        check(reference, describe(cheattable.CheatTable.load(copy)) == describe(table))
        for script in [e for entry in table.entries for e in entry.walk() if e.kind == cheattable.SCRIPT]:
            autoasm.check_script(script.script)

print('%d errors' % (errors,))
sys.exit(errors > 0)
