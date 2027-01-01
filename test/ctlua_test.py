#!/usr/bin/env python3
"""
    Test gui/ctlua.py: the language, the check of the names, and the limits.
"""

import builtins
import glob
import os
import sys
import time

builtins._ = lambda text: text
SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, os.path.join(SRC, 'gui'))

import cheattable
import ctlua


class FakeTarget():
    is_64bit = True
    pointer_size = 8
    def __init__(self):
        self.symbols = {}
        self.data = bytearray(256)
    def evaluate(self, text, allow_null=False):
        return int(text, 16)
    def read(self, address, size):
        return bytes(self.data[address:address + size]) if address + size <= len(self.data) else None
    def register_symbol(self, name, address):
        self.symbols[name.lower()] = (name, address)
    def unregister_symbol(self, name):
        self.symbols.pop(name.lower(), None)
    def refresh(self):
        pass


class FakeHost():
    def __init__(self):
        self.target = FakeTarget()
        self.log = []
        self.timers = {}
        self.pid = 0
        self.entries = []
        self.active = set()
    def get_target(self):
        return self.target
    def get_pid(self):
        return self.pid
    def find_process(self, name):
        return 42 if name == 'game.exe' else None
    def open_process(self, pid):
        self.pid = pid
        return True
    def start_timer(self, interval, function):
        handle = object()
        self.timers[handle] = (interval, function)
        return handle
    def stop_timer(self, handle):
        self.timers.pop(handle, None)
    def show_error(self, text):
        self.log.append('error: ' + text)
    def show_message(self, text):
        self.log.append(text)
    def print_text(self, text):
        self.log.append(text)
    def get_entries(self):
        return self.entries
    def is_active(self, entry):
        return id(entry) in self.active
    def set_active(self, entry, value):
        (self.active.add if value else self.active.discard)(id(entry))
    def get_value(self, entry):
        return '5'
    def set_value(self, entry, value):
        self.log.append('value ' + value)
    def set_description(self, entry, text):
        entry.description = text
    def get_address(self, entry):
        return 16
    def disable_without_execute(self, entries):
        self.active.clear()
    def get_symbol_names(self):
        return [name for name, _address in self.target.symbols.values()]
    def write_memory(self, address, data):
        self.target.data[address:address + len(data)] = data
        return True
    def auto_assemble(self, text):
        if 'bad' in text:
            raise ctlua.TargetError('bad script')


errors = 0

def check(name, condition, info=''):
    global errors
    if not condition:
        errors += 1
        print('FAILED:', name, info)


def run(text, host=None):
    return ctlua.LuaRuntime(host or FakeHost()).run(ctlua.LuaScript(text))


RESULTS = [
    ('return 1 + 2 * 3 ^ 2, 7 // 2, 7 / 2, -7 % 3, 2^-1', [19.0, 3, 3.5, 2, 0.5]),
    ('return "a" .. 1 .. 2.0, #"abc", not nil, 1 == 1.0, "1" == 1', ['a12.0', 3, True, True, False]),
    ('return 1 < 2 and "yes" or "no", nil == false', ['yes', False]),
    ('return -2^2, 2^3^2, 1 .. 2 == "12"', [-4.0, 512.0, True]),
    ('return 0xFF & 0x0F | 0x100 ~ 1, 1 << 63, -1 >> 60, ~0', [0x10f, -1 << 63, 15, -1]),
    ('return 0x7fffffffffffffff + 1', [-1 << 63]),
    ('local t = {1, 2, x = 3, [10] = 4, 5} return #t, t.x, t[10], t[3]', [3, 3, 4, 5]),
    ('local s = 0 for i = 10, 1, -3 do s = s + i end return s', [22]),
    ('local s = 0 for i, v in ipairs({4, 5, 6}) do if i == 3 then break end s = s + v end return s', [9]),
    ('local n = 0 for k, v in pairs({a = 1, b = 2, 3}) do n = n + v end return n', [6]),
    ('local i = 0 repeat local j = i i = i + 1 until j == 4 return i', [5]),
    ('local i = 0 while true do i = i + 1 if i > 5 then break end end return i', [6]),
    ('local function f(n) if n < 2 then return n end return f(n - 1) + f(n - 2) end return f(12)', [144]),
    ('local function f(...) return select("#", ...), ... end return f(1, nil, 3)', [3, 1, None, 3]),
    ('local function f(...) return ... end return (f(1, 2)), f(3, 4)', [1, 3, 4]),
    ('local a, b = 1 a, b = b, a return a, b', [None, 1]),
    ('local f = {} for i = 1, 3 do f[i] = function() return i end end return f[1](), f[3]()', [1, 3]),
    ('local o = {n = 1} function o:add(k) self.n = self.n + k return self end return o:add(2):add(3).n', [6]),
    ('return ("x"):rep(3), ("%d %s %.2f %X %%"):format(3, "a", 1.5, 255)', ['xxx', '3 a 1.50 FF %']),
    ('return ("key = value"):match("^(%w+)%s*=%s*(%w+)$")', ['key', 'value']),
    ('return ("hello world"):find("o w"), ("a.b"):find(".", 1, true)', [5, 2, 2]),
    ('return ("abc"):gsub("%w", "%0%0"), ("f(a(b)c)d"):match("%b()")', ['aabbcc', '(a(b)c)']),
    ('local r = "" for w in ("one two"):gmatch("%a+") do r = r .. w .. ";" end return r', ['one;two;']),
    ('return ("[x]"):match("[]]"), ("a-b"):gsub("[%-]", "+")', [']', 'a+b', 1]),
    ('local t = {3, 1, 2} table.sort(t, function(a, b) return a > b end) return table.concat(t, ",")', ['3,2,1']),
    ('local t = {1, 3} table.insert(t, 2, 2) return table.remove(t, 1), t[1], #t', [1, 2, 2]),
    ('return tonumber("0x10"), tonumber("ff", 16), tonumber("x"), tostring(nil)', [16, 255, None, 'nil']),
    ('return pcall(error, "oops")', [False, 'oops']),
    ('return math.floor(2.7), math.max(1, 5, 3), type(math.pi)', [2, 5, 'number']),
    ('--[[ a\ncomment ]] return [==[\nlong ]] text]==] -- end', ['long ]] text']),
    ('return "\\65\\x42\\n\\"", \'\\\\\'', ['AB\n"', '\\']),
    ('x = 5 local function g() return x end return g()', [5]),
    ('return 1/0 > 0, 0/0 ~= 0/0', [True, True]),
    ('writeInteger(16, -2) return readInteger("10"), readInteger(16, true), readBytes(16, 2)', [0xfffffffe, -2, 254, 255]),
    ('writeFloat(32, 1.5) return readFloat(32), readFloat(999), writeBytes(40, 1, 2)', [1.5, None, True]),
    ('writeString(60, "hey") return readString(60, 10)', ['hey']),
    ('return autoAssemble("x"), autoAssemble("bad")', [True, False, 'bad script']),
    ('registerSymbol("Sym", 0x20) return getAddress("20")', [32]),
    ('local s = 0 for i = 1, 5 do if i % 2 == 0 then goto next end s = s + i ::next:: end return s', [9]),
    ('local i = 0 ::top:: i = i + 1 if i < 4 then goto top end return i', [4]),
    ('for i = 1, 3 do for j = 1, 3 do if j == 2 then goto out end end end ::out:: return "ok"', ['ok']),
    ('local i = 0 while true do i = i + 1 do goto a end i = 100 ::a:: if i == 3 then break end end return i', [3]),
]

REFUSED = ['os.execute("id")', 'io.open("/etc/passwd")', 'require("os")', 'load("x")()', 'dofile("x")',
           'return _G', 'return _ENV', 'debug.getinfo(1)', 'getmetatable("")', 'setmetatable({}, {})', 'shellExecute("id")',
           'return ("").__class__', 'return ("").__class__.__mro__', 'return print.__globals__', 'string.dump(print)',
           'local x = createTimer(nil) x.function_ = 1', 'createForm()', 'print = 1', 'loadstring("x")',
           'executeCode(1)', 'injectDLL("x")', 'getInternet()', 'return string["__class__"].x']

INVALID = ['x =', 'if x then', 'f(', 'local 1', 'return return', '"abc', '[[abc', 'x = = 1', 'a.b', '1 = 2', 'x = @',
           'goto nowhere', 'do ::a:: end goto a', '::a:: ::a::', '::a:: local f = function() goto a end', 'goto 1', '::a']

ENDLESS = ['while true do end', '::a:: goto a', 'repeat until false', 'for i = 1, 1e300 do end', 'local function f() return f() end f()',
           'local s = "x" while true do s = s .. s end', 'local s = ("x"):rep(1e12)', 'pcall(function() while true do end end)',
           'local t = {} while true do t[#t + 1] = ("x"):rep(100000) .. #t end',
           '("a"):rep(5000):find(("a*"):rep(20) .. "b")', 'for i = 1, 100 do createTimer(nil) end',
           'local s = ("("):rep(1) .. "a" for i = 1, 1e9 do s:len() end', 'return 9^9^9, 2^(1e300)']

for text, expected in RESULTS:
    try:
        result = run(text)
    except Exception as e: # pylint: disable=broad-except
        check(text, False, repr(e))
        continue
    check(text, result == expected and [type(i) for i in result] == [type(i) for i in expected], repr(result))

for text in REFUSED + INVALID:
    try:
        check(text, False, 'was accepted, result %r' % (run(text),))
    except ctlua.LuaError:
        pass

for text in ENDLESS:
    start = time.monotonic()
    try:
        run(text)
        check(text, text.startswith('return 9'), 'was not stopped')
    except ctlua.LuaError as e:
        pass
    except Exception as e: # pylint: disable=broad-except
        check(text, False, repr(e))
    duration = time.monotonic() - start
    check(text, duration < 5, 'took %.1f s' % (duration,))

# Names that are only known at runtime must not reach Python either
for name in ('__class__', '__init__', 'properties', 'methods', 'get_item', 'host', 'function'):
    for owner in ('createTimer(nil)', 'print', 'getAddressList()', '("")', '(function() end)', 'string'):
        try:
            result = run('local k = "%s" .. "%s" return %s[k]' % (name[:3], name[3:], owner))
            check(owner + '[' + name + ']', result in ([], [None]), repr(result))
        except ctlua.LuaError:
            pass

# Nothing may run if a later line is not accepted
host = FakeHost()
try:
    run('showMessage("first")\nos.exit()', host)
    check('os.exit', False)
except ctlua.LuaError as e:
    check('names the line', 'line 2' in str(e) and 'os' in str(e), str(e))
    check('unsupported names', e.unsupported == ('os', 'exit') and e.line == 2, (e.unsupported, e.line))
check('nothing has run', host.log == [], host.log)

# Timers and entries
host = FakeHost()
entry = cheattable.Entry(cheattable.SCRIPT)
entry.description = 'My script'
entry.id = '7'
host.entries = [entry]
runtime = ctlua.LuaRuntime(host)
runtime.run(ctlua.LuaScript('''
    local count = 0
    t = createTimer(nil, false)
    t.Interval = 50
    t.OnTimer = function(timer)
        count = count + 1
        if count == 2 then timer.destroy() end
        getAddressList().getMemoryRecordByDescription('My script').Active = true
    end
    t.Enabled = true
    local r = AddressList[0]
    r.Value = 3
    showMessage(r.Description .. r.ID .. AddressList.Count)'''))
check('value and message', host.log == ['value 3', 'My script71'], host.log)
check('one timer', [i for i, _function in host.timers.values()] == [50])
tick = list(host.timers.values())[0][1]
check('timer goes on', tick() is True)
check('entry is active', host.active == {id(entry)})
check('timer is destroyed', tick() is False and not host.timers)
runtime.run(ctlua.LuaScript('t = createTimer(nil) t.OnTimer = function() error("no") end'))
handle, (_interval, tick) = list(host.timers.items())[0]
check('timer with an error stops', tick() is False)
host.stop_timer(handle) # GLib does this
check('error in a timer', 'no' in host.log[-1] and not runtime.timers[0].enabled, host.log)
runtime.close()
check('closed', not host.timers and not runtime.timers)

# The table that this feature was written for, it is not a part of the source code
for path in glob.glob(os.path.join(SRC, 'reference', '*.ct')):
    table = cheattable.CheatTable.load(path)
    if not table.lua:
        continue
    host = FakeHost()
    host.target.symbols = {'a': ('a', 1), 'b': ('b', 2)}
    runtime = ctlua.LuaRuntime(host)
    script = ctlua.LuaScript(table.lua)
    print(os.path.basename(path), 'uses', ', '.join(runtime.check(script)))
    runtime.run(script)
    for _interval, function in list(host.timers.values()):
        function()
    check('no errors', not any(i.startswith('error') for i in host.log), host.log)
    print('log', host.log, 'pid', host.pid, 'symbols', host.target.symbols, 'timers', len(host.timers))

print('%d errors' % (errors,))
sys.exit(errors > 0)
