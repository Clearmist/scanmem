"""
    The Lua code of cheat tables, translated into calls of an API of Game Conqueror

    There is no real Lua here. The code is parsed, compared with the API, and only
    runs if it uses nothing else. It cannot get to files, programs, or Python.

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
"""

import math
import re
import struct

from target import TargetError

MAX_STEPS = 300000        # for each call from outside, e.g. by a timer
MAX_STRING_SIZE = 1 << 20
MAX_TOTAL_SIZE = 64 << 20 # of all strings made during one call
MAX_NESTING = 60
MAX_CALL_DEPTH = 40
MAX_TIMERS = 50
MIN_TIMER_INTERVAL = 10   # in milliseconds
MAX_READ_SIZE = 1 << 20

KEYWORDS = {'and', 'break', 'do', 'else', 'elseif', 'end', 'false', 'for', 'function', 'goto', 'if', 'in',
            'local', 'nil', 'not', 'or', 'repeat', 'return', 'then', 'true', 'until', 'while'}
REGEX_TOKEN = re.compile(r'''
    (?P<space>\s+) |
    (?P<comment>--(?!\[=*\[)[^\n]*) |
    (?P<long>(?:--)?\[(?P<level>=*)\[) |
    (?P<name>[A-Za-z_]\w*) |
    (?P<number>0[xX][0-9a-fA-F]+ | (?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?) |
    (?P<string>"(?:[^"\\\n]|\\.|\\\n)*"|'(?:[^'\\\n]|\\.|\\\n)*') |
    (?P<operator>\.\.\.|\.\.|==|~=|<=|>=|<<|>>|//|::|[-+*/%^\#&~|<>=(){}\[\];:,.])
    ''', re.VERBOSE | re.DOTALL)
# operator -> (priority of its left side, of its right side)
BINARY_PRIORITIES = {'or': (1, 1), 'and': (2, 2), '<': (3, 3), '>': (3, 3), '<=': (3, 3), '>=': (3, 3),
                     '~=': (3, 3), '==': (3, 3), '|': (4, 4), '~': (5, 5), '&': (6, 6), '<<': (7, 7), '>>': (7, 7),
                     '..': (9, 8), '+': (10, 10), '-': (10, 10), '*': (11, 11), '/': (11, 11), '//': (11, 11),
                     '%': (11, 11), '^': (14, 13)}
UNARY_PRIORITY = 12


class LuaError(TargetError):
    def __init__(self, line, message, unsupported=()):
        super().__init__(_('Lua, line %d: %s') % (line, message) if line else _('Lua: %s') % (message,))
        self.line = line
        self.message = message
        self.unsupported = unsupported


class LuaLimitError(LuaError):
    """
    The code cannot catch this one
    """


# Parser. The nodes are tuples (kind, line, ...).

def _unescape(line, text):
    simple = {'n': '\n', 't': '\t', 'r': '\r', 'a': '\a', 'b': '\b', 'f': '\f', 'v': '\v', '\n': '\n'}
    def replace(match):
        code = match.group(1)
        if code[0] == 'x' and len(code) == 3:
            return chr(int(code[1:], 16))
        if code[0].isdigit():
            return chr(int(code) & 255)
        if code[0] == 'z':
            return ''
        if code in simple:
            return simple[code]
        if code in '\\"\'':
            return code
        raise LuaError(line, _('Bad character in a text: %s') % (match.group(),))
    return re.sub(r'\\(x[0-9a-fA-F]{2}|\d{1,3}|z\s*|.)', replace, text, flags=re.DOTALL)


def _tokenize(text):
    tokens = [] # (kind, value, line)
    pos = 0
    line = 1
    while pos < len(text):
        match = REGEX_TOKEN.match(text, pos)
        if not match:
            raise LuaError(line, _('This is not valid: %s') % (text[pos:pos + 20].split('\n')[0],))
        kind = match.lastgroup if match.lastgroup != 'level' else 'long'
        end = match.end()
        value = match.group()
        if match.group('long'):
            closing = ']' + match.group('level') + ']'
            end = text.find(closing, match.end())
            if end < 0:
                raise LuaError(line, _('The text has no end'))
            if not value.startswith('--'):
                content = text[match.end():end]
                tokens.append(('string', content[1:] if content.startswith('\n') else content, line))
            end += len(closing)
        elif kind == 'name':
            tokens.append(('keyword' if value in KEYWORDS else 'name', value, line))
        elif kind == 'number':
            if value[:2].lower() == '0x':
                number = _wrap(int(value, 16))
            elif re.fullmatch(r'\d+', value) and len(value) < 19:
                number = int(value)
            else:
                number = float(value)
            tokens.append(('number', number, line))
        elif kind == 'string':
            tokens.append(('string', _unescape(line, value[1:-1]), line))
        elif kind == 'operator':
            tokens.append(('operator', value, line))
        line += text.count('\n', pos, end)
        pos = end
    tokens.append(('end', None, line))
    return tokens


class _Parser():
    def __init__(self, text):
        self.tokens = _tokenize(text)
        self.pos = 0
        self.depth = 0
        self.gotos = [] # (line, name of the label), whose label was not found yet

    @property
    def line(self):
        return self.tokens[self.pos][2]

    def _is(self, value):
        kind, token, _line = self.tokens[self.pos]
        return kind in ('keyword', 'operator') and token == value

    def _accept(self, value):
        if self._is(value):
            self.pos += 1
            return True
        return False

    def _fail(self):
        kind, token, line = self.tokens[self.pos]
        raise LuaError(line, _('Unexpected end') if kind == 'end' else _('Unexpected %s') % (token,))

    def _expect(self, value):
        if not self._accept(value):
            self._fail()

    def _name(self):
        kind, token, _line = self.tokens[self.pos]
        if kind != 'name':
            self._fail()
        self.pos += 1
        return token

    def _enter(self):
        self.depth += 1
        if self.depth > MAX_NESTING:
            raise LuaError(self.line, _('Too many levels'))

    def parse(self):
        block = self._block()
        if self.tokens[self.pos][0] != 'end':
            self._fail()
        self._check_gotos()
        return block

    def _check_gotos(self):
        for line, name in self.gotos:
            raise LuaError(line, _('There is no label %s') % (name,))

    def _block(self):
        self._enter()
        statements = []
        outer_gotos = self.gotos
        self.gotos = []
        while True:
            kind, token, line = self.tokens[self.pos]
            if kind == 'end' or (kind == 'keyword' and token in ('end', 'else', 'elseif', 'until')):
                break
            if self._accept(';'):
                continue
            if self._accept('return'):
                values = []
                if not (self.tokens[self.pos][0] == 'end' or
                        any(self._is(i) for i in ('end', 'else', 'elseif', 'until', ';'))):
                    values = self._expressions()
                self._accept(';')
                statements.append(('return', line, values))
                break
            statements.append(self._statement())
        labels = set()
        for statement in statements:
            if statement[0] == 'label':
                if statement[2] in labels:
                    raise LuaError(statement[1], _('%s is defined more than once') % (statement[2],))
                labels.add(statement[2])
        # the label can also be in one of the blocks around this one
        self.gotos = outer_gotos + [i for i in self.gotos if i[1] not in labels]
        self.depth -= 1
        return statements

    def _statement(self):
        line = self.line
        if self._accept('if'):
            branches = []
            while True:
                condition = self._expression()
                self._expect('then')
                branches.append((condition, self._block()))
                if self._accept('elseif'):
                    continue
                otherwise = self._block() if self._accept('else') else None
                self._expect('end')
                return ('if', line, branches, otherwise)
        if self._accept('while'):
            condition = self._expression()
            self._expect('do')
            body = self._block()
            self._expect('end')
            return ('while', line, condition, body)
        if self._accept('do'):
            body = self._block()
            self._expect('end')
            return ('do', line, body)
        if self._accept('repeat'):
            body = self._block()
            self._expect('until')
            return ('repeat', line, body, self._expression())
        if self._accept('break'):
            return ('break', line)
        if self._accept('goto'):
            name = self._name()
            self.gotos.append((line, name))
            return ('goto', line, name)
        if self._accept('::'):
            name = self._name()
            self._expect('::')
            return ('label', line, name)
        if self._accept('for'):
            names = [self._name()]
            if self._accept('='):
                limits = self._expressions()
                if len(limits) not in (2, 3):
                    self._fail()
                self._expect('do')
                body = self._block()
                self._expect('end')
                return ('for', line, names[0], limits, body)
            while self._accept(','):
                names.append(self._name())
            self._expect('in')
            values = self._expressions()
            self._expect('do')
            body = self._block()
            self._expect('end')
            return ('forin', line, names, values, body)
        if self._accept('function'):
            target = ('variable', line, self._name())
            is_method = False
            while self._is('.') or self._is(':'):
                is_method = self._is(':')
                self.pos += 1
                target = ('index', line, target, ('constant', line, self._name()))
                if is_method:
                    break
            return ('assign', line, [target], [self._function(line, is_method)])
        if self._accept('local'):
            if self._accept('function'):
                name = self._name()
                return ('localfunction', line, name, self._function(line, False))
            names = []
            while True:
                names.append(self._name())
                if self._accept('<'): # const or close
                    self._name()
                    self._expect('>')
                if not self._accept(','):
                    break
            return ('local', line, names, self._expressions() if self._accept('=') else [])
        expression = self._suffixed()
        if self._is('=') or self._is(','):
            targets = [expression]
            while self._accept(','):
                targets.append(self._suffixed())
            self._expect('=')
            if any(i[0] not in ('variable', 'index') for i in targets):
                self._fail()
            return ('assign', line, targets, self._expressions())
        if expression[0] not in ('call', 'method'):
            self._fail()
        return ('expression', line, expression)

    def _function(self, line, is_method):
        names = ['self'] if is_method else []
        has_rest = False
        self._expect('(')
        while not self._is(')'):
            if self._accept('...'):
                has_rest = True
                break
            names.append(self._name())
            if not self._accept(','):
                break
        self._expect(')')
        outer_gotos = self.gotos
        self.gotos = []
        body = self._block()
        self._check_gotos() # they cannot leave the function
        self.gotos = outer_gotos
        self._expect('end')
        return ('function', line, names, has_rest, body)

    def _expressions(self):
        result = [self._expression()]
        while self._accept(','):
            result.append(self._expression())
        return result

    def _expression(self, limit=0):
        self._enter()
        kind, token, line = self.tokens[self.pos]
        if kind in ('keyword', 'operator') and token in ('not', '-', '#', '~'):
            self.pos += 1
            left = ('unary', line, token, self._expression(UNARY_PRIORITY))
        else:
            left = self._simple()
        while True:
            kind, token, line = self.tokens[self.pos]
            if kind not in ('keyword', 'operator') or token not in BINARY_PRIORITIES \
                    or BINARY_PRIORITIES[token][0] <= limit:
                break
            self.pos += 1
            left = ('binary', line, token, left, self._expression(BINARY_PRIORITIES[token][1]))
        self.depth -= 1
        return left

    def _simple(self):
        kind, token, line = self.tokens[self.pos]
        if kind in ('number', 'string'):
            self.pos += 1
            return ('constant', line, token)
        for name, value in (('nil', None), ('true', True), ('false', False)):
            if self._accept(name):
                return ('constant', line, value)
        if self._accept('...'):
            return ('rest', line)
        if self._accept('function'):
            return self._function(line, False)
        if self._is('{'):
            return self._table()
        return self._suffixed()

    def _table(self):
        line = self.line
        self._expect('{')
        items = [] # (key or None, value)
        while not self._is('}'):
            if self._accept('['):
                key = self._expression()
                self._expect(']')
                self._expect('=')
            elif self.tokens[self.pos][0] == 'name' and self.tokens[self.pos + 1][:2] == ('operator', '='):
                key = ('constant', self.line, self._name())
                self._expect('=')
            else:
                key = None
            items.append((key, self._expression()))
            if not self._accept(',') and not self._accept(';'):
                break
        self._expect('}')
        return ('table', line, items)

    def _suffixed(self):
        line = self.line
        if self._accept('('):
            result = ('single', line, self._expression())
            self._expect(')')
        else:
            result = ('variable', line, self._name())
        while True:
            line = self.line
            if self._accept('.'):
                result = ('index', line, result, ('constant', line, self._name()))
            elif self._accept('['):
                result = ('index', line, result, self._expression())
                self._expect(']')
            elif self._accept(':'):
                name = self._name()
                result = ('method', line, result, name, self._arguments())
            elif self._is('(') or self._is('{') or self.tokens[self.pos][0] == 'string':
                result = ('call', line, result, self._arguments())
            else:
                return result

    def _arguments(self):
        kind, token, line = self.tokens[self.pos]
        if kind == 'string':
            self.pos += 1
            return [('constant', line, token)]
        if self._is('{'):
            return [self._table()]
        self._expect('(')
        result = [] if self._is(')') else self._expressions()
        self._expect(')')
        return result


# Check of the names, before anything runs

class _NameCheck():
    def __init__(self):
        self.globals_read = []   # (line, name)
        self.globals_written = set()
        self.members_read = []   # (line, name, global that it belongs to, or None)
        self.members_written = set()

    def _block(self, block, scope):
        scope = set(scope)
        for statement in block:
            self._statement(statement, scope)
        return scope

    def _statement(self, node, scope):
        kind = node[0]
        if kind == 'if':
            for condition, body in node[2]:
                self._expression(condition, scope)
                self._block(body, scope)
            self._block(node[3] or [], scope)
        elif kind == 'while':
            self._expression(node[2], scope)
            self._block(node[3], scope)
        elif kind == 'do':
            self._block(node[2], scope)
        elif kind == 'repeat':
            self._expression(node[3], self._block(node[2], scope))
        elif kind == 'for':
            for i in node[3]:
                self._expression(i, scope)
            self._block(node[4], scope | {node[2]})
        elif kind == 'forin':
            for i in node[3]:
                self._expression(i, scope)
            self._block(node[4], scope | set(node[2]))
        elif kind == 'local':
            for i in node[3]:
                self._expression(i, scope)
            scope.update(node[2])
        elif kind == 'localfunction':
            scope.add(node[2])
            self._expression(node[3], scope)
        elif kind == 'assign':
            for i in node[3]:
                self._expression(i, scope)
            for target in node[2]:
                if target[0] == 'variable':
                    if target[2] not in scope:
                        self.globals_written.add(target[2])
                else:
                    self._expression(target[2], scope)
                    if target[3][0] == 'constant':
                        self.members_written.add(target[3][2])
                    self._expression(target[3], scope)
        elif kind == 'expression':
            self._expression(node[2], scope)
        elif kind == 'return':
            for i in node[2]:
                self._expression(i, scope)

    def _member(self, node, name, scope):
        owner = node[2]
        is_global = owner[0] == 'variable' and owner[2] not in scope
        self.members_read.append((node[1], name, owner[2] if is_global else None))

    def _expression(self, node, scope):
        kind = node[0]
        if kind == 'variable':
            if node[2] not in scope:
                self.globals_read.append((node[1], node[2]))
        elif kind == 'index':
            self._expression(node[2], scope)
            if node[3][0] == 'constant' and isinstance(node[3][2], str):
                self._member(node, node[3][2], scope)
            else:
                self._expression(node[3], scope)
        elif kind == 'method':
            self._expression(node[2], scope)
            self._member(node, node[3], scope)
            for i in node[4]:
                self._expression(i, scope)
        elif kind == 'call':
            self._expression(node[2], scope)
            for i in node[3]:
                self._expression(i, scope)
        elif kind == 'function':
            self._block(node[4], scope | set(node[2]))
        elif kind == 'table':
            for key, value in node[2]:
                if key is not None:
                    if key[0] == 'constant':
                        self.members_written.add(key[2])
                    self._expression(key, scope)
                self._expression(value, scope)
        elif kind == 'unary':
            self._expression(node[3], scope)
        elif kind == 'binary':
            self._expression(node[3], scope)
            self._expression(node[4], scope)
        elif kind == 'single':
            self._expression(node[2], scope)

    def run(self, block):
        self._block(block, set())
        return self


class LuaScript():
    """
    Parsed code. Raises LuaError if it is not valid.
    """
    def __init__(self, text):
        self.block = _Parser(text.replace('\r\n', '\n')).parse()
        self.names = _NameCheck().run(self.block)


# Values: None, bool, int, float, and str stand for themselves

class LuaTable():
    def __init__(self, items=()):
        self.items = {}
        for i, value in enumerate(items, 1):
            if value is not None:
                self.items[i] = value

    @staticmethod
    def _key(key):
        if isinstance(key, bool):
            return ('bool', key) # Python cannot tell it from a number
        if isinstance(key, float) and key.is_integer():
            return int(key)
        return key

    def get(self, key):
        return self.items.get(self._key(key))

    def set(self, key, value):
        key = self._key(key)
        if value is None:
            self.items.pop(key, None)
        else:
            self.items[key] = value

    def length(self):
        n = len(self.items)
        if n and n not in self.items: # there are also other keys
            n = 0
            while n + 1 in self.items:
                n += 1
        return n

    def to_list(self):
        return [self.items[i] for i in range(1, self.length() + 1)]

    def pairs(self):
        return [(key[1] if isinstance(key, tuple) else key, value) for key, value in self.items.items()]


class LuaFunction():
    def __init__(self, node, scope):
        self.node = node
        self.scope = scope


class Builtin():
    def __init__(self, function, owner=None):
        self.function = function
        self.owner = owner # the object of a method


class ApiObject():
    """
    An object of the API. The code can only use what is in these dictionaries, with names in lower case.

    properties: name -> (function to get it, function to set it or None)
    methods: name -> function
    get_item: function that returns the item with an index
    """
    def __init__(self, name, properties=None, methods=None, get_item=None):
        self.name = name
        self.properties = properties or {}
        self.methods = methods or {}
        self.get_item = get_item


class _Scope():
    __slots__ = ('variables', 'parent')
    def __init__(self, parent=None):
        self.variables = {}
        self.parent = parent

    def find(self, name):
        scope = self
        while scope is not None:
            if name in scope.variables:
                return scope.variables
            scope = scope.parent
        return None


class _Break(Exception):
    pass


class _Goto(Exception):
    def __init__(self, name):
        super().__init__()
        self.name = name


class _Return(Exception):
    def __init__(self, values):
        super().__init__()
        self.values = values


# integers have 64 bits
def _wrap(number):
    return (number + (1 << 63)) % (1 << 64) - (1 << 63)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def to_number(value):
    if _is_number(value):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            if re.fullmatch(r'[+-]?0[xX][0-9a-fA-F]+', text):
                return _wrap(int(text, 16))
            if re.fullmatch(r'[+-]?\d{1,18}', text):
                return int(text)
            if re.fullmatch(r'[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?', text):
                return float(text)
        except ValueError:
            pass
    return None


def to_string(value):
    if value is None:
        return 'nil'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e15:
            return '%.1f' % (value,)
        return '%.14g' % (value,)
    if isinstance(value, (int, str)):
        return str(value)
    return '%s: %08x' % (type_name(value), id(value) & 0xffffffff)


def type_name(value):
    if value is None:
        return 'nil'
    if isinstance(value, bool):
        return 'boolean'
    if _is_number(value):
        return 'number'
    if isinstance(value, str):
        return 'string'
    if isinstance(value, LuaTable):
        return 'table'
    return 'userdata' if isinstance(value, ApiObject) else 'function'


def _is_true(value):
    return value is not None and value is not False


def _is_equal(a, b):
    if _is_number(a) and _is_number(b) or isinstance(a, str) and isinstance(b, str):
        return a == b
    if isinstance(a, bool) and isinstance(b, bool):
        return a == b
    return a is b


class LuaRuntime():
    """
    Runs scripts that only use the API

    host: a LuaHost, see cheatlist.py
    """
    def __init__(self, host):
        self.host = host
        self.globals = {}
        self.known_members = set()
        self.timers = []
        self.steps = 0
        self.depth = 0
        self.total_size = 0
        self.api = _make_api(self)
        self.api_members = {}
        for name, value in self.api.items():
            if isinstance(value, LuaTable):
                self.api_members[name] = set(value.items)
        self.string_methods = self.api['string']

    # Checks

    def check(self, script, extra_globals=()):
        """
        Raises LuaError if the script uses anything that is not in the API. Returns the names
        of the API that it uses.
        """
        names = script.names
        known = names.globals_written | set(self.globals) | set(extra_globals)
        members = names.members_written | self.known_members
        members = {i.lower() for i in members if isinstance(i, str)} | API_MEMBERS
        problems = {}
        used = set()
        for line, name in names.globals_read:
            if name in self.api:
                if not isinstance(self.api[name], LuaTable) and name not in BASIC_FUNCTIONS:
                    used.add(name)
            elif name not in known:
                problems.setdefault(name, line)
        for line, name, owner in names.members_read:
            if owner in self.api_members and owner not in known:
                if name not in self.api_members[owner]:
                    problems.setdefault('%s.%s' % (owner, name), line)
            elif name.lower() not in members and name not in self.string_methods.items:
                problems.setdefault(name, line)
        changed = names.globals_written & set(self.api)
        for name in changed:
            problems.setdefault(name, 0)
        if problems:
            text = ', '.join(_('%s (line %d)') % (name, line) if line else name
                             for name, line in sorted(problems.items(), key=lambda i: i[1]))
            error = LuaError(0, _('This code is not run because Game Conqueror does not support: %s') % (text,),
                             tuple(sorted(problems, key=problems.get)))
            error.line = min(filter(None, problems.values()), default=0) # the text has all lines
            raise error
        return sorted(used)

    def run(self, script, variables=None):
        """
        Checks and runs a script, returns the list of its results
        """
        self.check(script, variables or ())
        self.known_members |= script.names.members_written
        scope = _Scope()
        scope.variables.update(variables or {})
        return self._start(lambda: self._run_body(script.block, scope, None))

    def make_record(self, entry):
        """
        Returns the object that stands for an entry of the cheat list, e.g. as the variable memrec
        """
        return _make_record(self, entry)

    def call(self, function, arguments=()):
        return self._start(lambda: self._call(0, function, list(arguments)))

    # the outermost call of anything
    def _start(self, function):
        if self.depth == 0:
            self.steps = 0
            self.total_size = 0
        self.depth += 1
        try:
            return function()
        except RecursionError:
            raise LuaLimitError(0, _('Too many levels')) from None
        except _Break:
            raise LuaError(0, _('Unexpected %s') % ('break',)) from None
        finally:
            self.depth -= 1

    def close(self):
        """
        Stops all timers
        """
        for timer in self.timers:
            timer.stop()
        self.timers = []
        self.globals = {}

    def count_step(self, line=0, count=1):
        self.steps += count
        if self.steps > MAX_STEPS:
            raise LuaLimitError(line, _('The code was stopped because it takes too long'))

    def check_size(self, size):
        self.total_size += size
        if size > MAX_STRING_SIZE or self.total_size > MAX_TOTAL_SIZE:
            raise LuaLimitError(0, _('The code was stopped because it needs too much memory'))

    # Statements

    def _run_body(self, block, scope, rest):
        try:
            self._run_block(block, scope, rest)
        except _Return as e:
            return e.values
        return []

    def _run_block(self, block, scope, rest):
        pos = 0
        while pos < len(block):
            node = block[pos]
            self.count_step(node[1])
            try:
                getattr(self, '_run_' + node[0])(node, scope, rest)
            except _Goto as e:
                for pos, node in enumerate(block):
                    if node[0] == 'label' and node[2] == e.name:
                        break
                else:
                    raise # it is in a block around this one
            pos += 1

    def _run_label(self, node, scope, rest):
        pass

    def _run_goto(self, node, scope, rest):
        raise _Goto(node[2])

    def _run_if(self, node, scope, rest):
        for condition, body in node[2]:
            if _is_true(self._evaluate(condition, scope, rest)):
                self._run_block(body, _Scope(scope), rest)
                return
        if node[3]:
            self._run_block(node[3], _Scope(scope), rest)

    def _run_while(self, node, scope, rest):
        try:
            while _is_true(self._evaluate(node[2], scope, rest)):
                self.count_step(node[1])
                self._run_block(node[3], _Scope(scope), rest)
        except _Break:
            pass

    def _run_do(self, node, scope, rest):
        self._run_block(node[2], _Scope(scope), rest)

    def _run_repeat(self, node, scope, rest):
        try:
            while True:
                self.count_step(node[1])
                inner = _Scope(scope)
                self._run_block(node[2], inner, rest)
                if _is_true(self._evaluate(node[3], inner, rest)):
                    break
        except _Break:
            pass

    def _run_break(self, node, scope, rest):
        raise _Break()

    def _run_for(self, node, scope, rest):
        limits = [to_number(self._evaluate(i, scope, rest)) for i in node[3]]
        if any(i is None for i in limits):
            raise LuaError(node[1], _('This needs a number'))
        value, end = limits[:2]
        step = limits[2] if len(limits) == 3 else 1
        if step == 0:
            raise LuaError(node[1], _('This needs a number'))
        try:
            while value <= end if step > 0 else value >= end:
                self.count_step(node[1])
                inner = _Scope(scope)
                inner.variables[node[2]] = value
                self._run_block(node[4], inner, rest)
                value += step
        except _Break:
            pass

    def _run_forin(self, node, scope, rest):
        values = self._evaluate_list(node[3], scope, rest) + [None, None, None]
        function, state, control = values[:3]
        try:
            while True:
                self.count_step(node[1])
                results = self._call(node[1], function, [state, control])
                control = results[0] if results else None
                if control is None:
                    break
                inner = _Scope(scope)
                for i, name in enumerate(node[2]):
                    inner.variables[name] = results[i] if i < len(results) else None
                self._run_block(node[4], inner, rest)
        except _Break:
            pass

    def _run_local(self, node, scope, rest):
        values = self._evaluate_list(node[3], scope, rest)
        for i, name in enumerate(node[2]):
            scope.variables[name] = values[i] if i < len(values) else None

    def _run_localfunction(self, node, scope, rest):
        scope.variables[node[2]] = LuaFunction(node[3], scope)

    def _run_assign(self, node, scope, rest):
        values = self._evaluate_list(node[3], scope, rest)
        targets = []
        for target in node[2]:
            if target[0] == 'variable':
                targets.append((scope.find(target[2]), target[2]))
            else:
                targets.append((self._evaluate(target[2], scope, rest), self._evaluate(target[3], scope, rest)))
        for i, (node_target, (owner, key)) in enumerate(zip(node[2], targets)):
            value = values[i] if i < len(values) else None
            if node_target[0] == 'variable':
                if owner is None:
                    owner = self.globals
                owner[key] = value
            else:
                self._set_index(node[1], owner, key, value)

    def _run_expression(self, node, scope, rest):
        self._evaluate(node[2], scope, rest)

    def _run_return(self, node, scope, rest):
        raise _Return(self._evaluate_list(node[2], scope, rest))

    # Expressions

    def _evaluate_list(self, nodes, scope, rest):
        result = []
        for i, node in enumerate(nodes):
            if i == len(nodes) - 1 and node[0] in ('call', 'method', 'rest'):
                result += self._evaluate_all(node, scope, rest)
            else:
                result.append(self._evaluate(node, scope, rest))
        return result

    # returns all results of a call
    def _evaluate_all(self, node, scope, rest):
        self.count_step(node[1])
        if node[0] == 'rest':
            return list(rest or [])
        if node[0] == 'call':
            function = self._evaluate(node[2], scope, rest)
            return self._call(node[1], function, self._evaluate_list(node[3], scope, rest), node[2])
        owner = self._evaluate(node[2], scope, rest)
        function = self._get_index(node[1], owner, node[3])
        return self._call(node[1], function, [owner] + self._evaluate_list(node[4], scope, rest), node)

    def _evaluate(self, node, scope, rest):
        kind = node[0]
        if kind == 'constant':
            return node[2]
        if kind == 'variable':
            name = node[2]
            variables = scope.find(name)
            if variables is not None:
                return variables[name]
            if name in self.globals:
                return self.globals[name]
            return self.api.get(name)
        if kind in ('call', 'method', 'rest'):
            values = self._evaluate_all(node, scope, rest)
            return values[0] if values else None
        self.count_step(node[1])
        if kind == 'index':
            return self._get_index(node[1], self._evaluate(node[2], scope, rest), self._evaluate(node[3], scope, rest))
        if kind == 'single':
            return self._evaluate(node[2], scope, rest)
        if kind == 'function':
            return LuaFunction(node, scope)
        if kind == 'table':
            table = LuaTable()
            index = 1
            for i, (key, value) in enumerate(node[2]):
                if key is not None:
                    table.set(self._evaluate(key, scope, rest), self._evaluate(value, scope, rest))
                    continue
                values = self._evaluate_list([value], scope, rest) if i == len(node[2]) - 1 \
                         else [self._evaluate(value, scope, rest)]
                for value in values:
                    table.set(index, value)
                    index += 1
            return table
        if kind == 'unary':
            return self._unary(node[1], node[2], self._evaluate(node[3], scope, rest))
        # binary
        operator = node[2]
        left = self._evaluate(node[3], scope, rest)
        if operator == 'and':
            return self._evaluate(node[4], scope, rest) if _is_true(left) else left
        if operator == 'or':
            return left if _is_true(left) else self._evaluate(node[4], scope, rest)
        return self._binary(node[1], operator, left, self._evaluate(node[4], scope, rest))

    def _unary(self, line, operator, value):
        if operator == 'not':
            return not _is_true(value)
        if operator == '#':
            if isinstance(value, str):
                return len(value)
            if isinstance(value, LuaTable):
                return value.length()
            raise LuaError(line, _('%s has no length') % (type_name(value),))
        number = to_number(value)
        if number is None:
            raise LuaError(line, _('This needs a number'))
        if operator == '-':
            return _wrap(-number) if isinstance(number, int) else -number
        return ~self._to_int(line, number)

    @staticmethod
    def _to_int(line, value):
        number = to_number(value)
        if isinstance(number, float) and number.is_integer():
            number = int(number)
        if not isinstance(number, int):
            raise LuaError(line, _('This needs a whole number'))
        return _wrap(number)

    def _binary(self, line, operator, a, b):
        if operator == '==':
            return _is_equal(a, b)
        if operator == '~=':
            return not _is_equal(a, b)
        if operator == '..':
            if not all(isinstance(i, str) or _is_number(i) for i in (a, b)):
                raise LuaError(line, _('%s cannot be joined to a text') % (
                    type_name(a if not isinstance(a, str) and not _is_number(a) else b),))
            result = to_string(a) + to_string(b)
            self.check_size(len(result))
            return result
        if operator in ('<', '>', '<=', '>='):
            if not (_is_number(a) and _is_number(b) or isinstance(a, str) and isinstance(b, str)):
                raise LuaError(line, _('%s and %s cannot be compared') % (type_name(a), type_name(b)))
            return {'<': a < b, '>': a > b, '<=': a <= b, '>=': a >= b}[operator]
        if operator in ('&', '|', '~', '<<', '>>'):
            a, b = self._to_int(line, a) % (1 << 64), self._to_int(line, b)
            if operator in ('<<', '>>'):
                if operator == '>>':
                    b = -b
                return 0 if abs(b) >= 64 else _wrap(a << b if b >= 0 else a >> -b)
            b %= 1 << 64
            return _wrap({'&': a & b, '|': a | b, '~': a ^ b}[operator])
        a, b = to_number(a), to_number(b)
        if a is None or b is None:
            raise LuaError(line, _('This needs a number'))
        are_ints = isinstance(a, int) and isinstance(b, int)
        try:
            if operator == '+':
                result = a + b
            elif operator == '-':
                result = a - b
            elif operator == '*':
                result = a * b
            elif operator == '/':
                return float(a) / float(b)
            elif operator == '//':
                result = a // b
            elif operator == '%':
                result = a % b
            else:
                return math.pow(a, b)
        except ZeroDivisionError:
            if are_ints and operator != '/':
                raise LuaError(line, _('Division by zero')) from None
            return math.nan if a == 0 or a != a or operator == '%' else math.copysign(math.inf, a) * math.copysign(1, b)
        except (OverflowError, ValueError):
            return math.nan
        return _wrap(result) if are_ints else result

    # Objects

    def _get_index(self, line, owner, key):
        if isinstance(owner, LuaTable):
            return owner.get(key)
        if isinstance(owner, str):
            return self.string_methods.get(key)
        if isinstance(owner, ApiObject):
            if isinstance(key, str):
                name = key.lower()
                if name in owner.properties:
                    return owner.properties[name][0]()
                if name in owner.methods:
                    return Builtin(owner.methods[name], owner)
            elif owner.get_item is not None:
                return owner.get_item(self._to_int(line, key))
            raise LuaError(line, _('Game Conqueror does not support %s') % ('%s.%s' % (owner.name, to_string(key)),),
                           ('%s.%s' % (owner.name, to_string(key)),))
        raise LuaError(line, _('%s has no member %s') % (type_name(owner), to_string(key)))

    def _set_index(self, line, owner, key, value):
        if isinstance(owner, LuaTable):
            if key is None or key != key or any(owner is i for i in self.api.values()):
                raise LuaError(line, _('This cannot be changed'))
            self.check_size(1)
            owner.set(key, value)
            return
        if isinstance(owner, ApiObject):
            setter = owner.properties.get(to_string(key).lower(), (None, None))[1]
            if setter is None:
                raise LuaError(line, _('Game Conqueror does not support %s') % ('%s.%s' % (owner.name, to_string(key)),),
                               ('%s.%s' % (owner.name, to_string(key)),))
            setter(value)
            return
        raise LuaError(line, _('%s has no member %s') % (type_name(owner), to_string(key)))

    def _call(self, line, function, arguments, node=None):
        if isinstance(function, Builtin):
            # obj.method() and obj:method() are the same for objects of the API
            if function.owner is not None and arguments and arguments[0] is function.owner:
                arguments = arguments[1:]
            try:
                result = function.function(*arguments)
            except LuaError as e:
                if not e.line and line:
                    raise type(e)(line, e.message) from None
                raise
            except TargetError as e:
                raise LuaError(line, str(e)) from None
            except (TypeError, ValueError, OverflowError, IndexError, struct.error):
                raise LuaError(line, _('Wrong arguments')) from None
            if isinstance(result, list):
                return result
            return [result]
        if not isinstance(function, LuaFunction):
            name = node[2] if node and node[0] == 'variable' else node[3][2] if node and node[0] == 'index' \
                   and node[3][0] == 'constant' else type_name(function)
            raise LuaError(line, _('%s is not a function') % (name,))
        if self.depth > MAX_CALL_DEPTH:
            raise LuaLimitError(line, _('Too many levels'))
        _kind, _line, names, has_rest, body = function.node
        scope = _Scope(function.scope)
        for i, name in enumerate(names):
            scope.variables[name] = arguments[i] if i < len(arguments) else None
        self.depth += 1
        try:
            return self._run_body(body, scope, arguments[len(names):] if has_rest else None)
        finally:
            self.depth -= 1


# Patterns of Lua, see the chapter "Patterns" of its manual

class _Matcher():
    def __init__(self, runtime, text, pattern):
        self.runtime = runtime
        self.text = text
        self.pattern = pattern
        self.captures = [] # [start, end], end is None while it is open and -1 for a position

    CLASSES = {'a': str.isalpha, 'd': lambda c: c in '0123456789', 'l': str.islower, 's': str.isspace,
               'u': str.isupper, 'w': str.isalnum, 'x': lambda c: c in '0123456789abcdefABCDEF',
               'p': lambda c: c.isprintable() and not c.isalnum() and not c.isspace(),
               'c': lambda c: ord(c) < 32 or ord(c) == 127}

    def _fail(self):
        raise LuaError(0, _('Bad pattern: %s') % (self.pattern,))

    def _class_end(self, p):
        pattern = self.pattern
        char = pattern[p]
        p += 1
        if char == '%':
            if p >= len(pattern):
                self._fail()
            return p + 1
        if char == '[':
            if p < len(pattern) and pattern[p] == '^':
                p += 1
            first = True
            while first or pattern[p:p + 1] != ']':
                if p >= len(pattern):
                    self._fail()
                p += 2 if pattern[p] == '%' else 1
                first = False
            return p + 1
        return p

    def _is_class(self, char, name):
        test = self.CLASSES.get(name.lower())
        if test is None:
            return char == name
        return test(char) != name.isupper()

    def _matches(self, s, p, end):
        if s >= len(self.text):
            return False
        char = self.text[s]
        pattern = self.pattern
        if pattern[p] == '.':
            return True
        if pattern[p] == '%':
            return self._is_class(char, pattern[p + 1])
        if pattern[p] != '[':
            return pattern[p] == char
        p += 1
        end -= 1
        negated = pattern[p] == '^'
        if negated:
            p += 1
        while p < end:
            if pattern[p] == '%':
                if self._is_class(char, pattern[p + 1]):
                    return not negated
                p += 2
            elif p + 2 < end and pattern[p + 1] == '-':
                if pattern[p] <= char <= pattern[p + 2]:
                    return not negated
                p += 3
            else:
                if pattern[p] == char:
                    return not negated
                p += 1
        return negated

    # Returns the end of the match, or None
    def match(self, s, p):
        text, pattern = self.text, self.pattern
        while True:
            self.runtime.count_step()
            if p >= len(pattern):
                return s
            char = pattern[p]
            if char == '(':
                is_position = pattern[p + 1:p + 2] == ')'
                self.captures.append([s, -1 if is_position else None])
                result = self.match(s, p + (2 if is_position else 1))
                if result is None:
                    self.captures.pop()
                return result
            if char == ')':
                for capture in reversed(self.captures):
                    if capture[1] is None:
                        break
                else:
                    self._fail()
                capture[1] = s
                result = self.match(s, p + 1)
                if result is None:
                    capture[1] = None
                return result
            if char == '$' and p + 1 == len(pattern):
                return s if s == len(text) else None
            if char == '%' and pattern[p + 1:p + 2] == 'b':
                if p + 3 >= len(pattern):
                    self._fail()
                opening, closing = pattern[p + 2], pattern[p + 3]
                if text[s:s + 1] != opening:
                    return None
                level = 1
                s += 1
                while level:
                    self.runtime.count_step()
                    if s >= len(text):
                        return None
                    level += -1 if text[s] == closing else int(text[s] == opening)
                    s += 1
                p += 4
                continue
            if char == '%' and pattern[p + 1:p + 2].isdigit():
                index = int(pattern[p + 1]) - 1
                if not 0 <= index < len(self.captures) or self.captures[index][1] is None:
                    self._fail()
                part = self.get_capture(index)
                if not isinstance(part, str) or not text.startswith(part, s):
                    return None
                s += len(part)
                p += 2
                continue
            end = self._class_end(p)
            suffix = pattern[end:end + 1]
            if suffix == '?':
                if self._matches(s, p, end):
                    result = self.match(s + 1, end + 1)
                    if result is not None:
                        return result
                p = end + 1
                continue
            if suffix in ('*', '+'):
                count = 0
                while self._matches(s + count, p, end):
                    self.runtime.count_step()
                    count += 1
                while count >= (1 if suffix == '+' else 0):
                    result = self.match(s + count, end + 1)
                    if result is not None:
                        return result
                    count -= 1
                return None
            if suffix == '-':
                while True:
                    result = self.match(s, end + 1)
                    if result is not None:
                        return result
                    if not self._matches(s, p, end):
                        return None
                    s += 1
            if not self._matches(s, p, end):
                return None
            s += 1
            p = end

    def get_capture(self, index):
        start, end = self.captures[index]
        if end is None:
            self._fail()
        return start + 1 if end == -1 else self.text[start:end]

    # Returns (start, end) of the first match, or None
    def search(self, start):
        anchored = self.pattern.startswith('^')
        for s in range(start, len(self.text) + 1):
            self.captures = []
            end = self.match(s, 1 if anchored else 0)
            if end is not None:
                return s, end
            if anchored:
                break
        return None

    def get_captures(self, start, end):
        return [self.get_capture(i) for i in range(len(self.captures))] or [self.text[start:end]]


# The API

# these say nothing about what the code does
BASIC_FUNCTIONS = {'assert', 'error', 'ipairs', 'pairs', 'next', 'select', 'tonumber', 'tostring', 'type', 'unpack',
                   'pcall', 'print', 'bOr', 'bAnd', 'bXor', 'bShl', 'bShr', 'bNot', 'getMainForm', 'syntaxcheck',
                   'inMainThread', 'getCheatEngineVersion', 'targetIs64Bit', 'memrec', 'synchronize'}
# Members of all objects, in lower case. See the functions _make_* below.
API_MEMBERS = {'interval', 'ontimer', 'enabled', 'destroy', 'setinterval', 'getinterval', 'setontimer', 'setenabled',
               'getenabled',
               'count', 'getcount', 'getmemoryrecord', 'getmemoryrecordbydescription', 'getmemoryrecordbyid',
               'disableallwithoutexecute',
               'active', 'value', 'description', 'id', 'index', 'address', 'currentaddress', 'getaddress', 'getvalue',
               'setvalue', 'getdescription', 'setdescription', 'getactive', 'setactive', 'getid', 'child', 'parent',
               'disablewithoutexecute',
               'frmsymbolhandler', 'miuserdefinedsymbols', 'onclick', 'doclick', 'visible', 'show', 'hide', 'close',
               'listview1', 'items', 'item', 'caption'}


class _Timer():
    def __init__(self, runtime):
        self.runtime = runtime
        self.interval = 1000
        self.function = None
        self.enabled = True
        self.once = False
        self._handle = None

    def stop(self):
        if self._handle is not None:
            self.runtime.host.stop_timer(self._handle)
            self._handle = None

    def update(self):
        self.stop()
        if self.enabled and self.function is not None and self in self.runtime.timers:
            self._handle = self.runtime.host.start_timer(self.interval, self._tick)

    # returns False to stop
    def _tick(self):
        if self._handle is None:
            return False
        if self.once:
            self._handle = None
            self.runtime.timers.remove(self)
        try:
            self.runtime.call(self.function, [self.object])
        except LuaError as e:
            # do not show the same error again and again
            self.enabled = False
            self._handle = None
            self.runtime.host.show_error(str(e))
            return False
        return self._handle is not None and not self.once


def _make_timer(runtime, *arguments):
    if len(runtime.timers) >= MAX_TIMERS:
        raise LuaError(0, _('There are too many timers'))
    timer = _Timer(runtime)

    def set_interval(value):
        timer.interval = max(MIN_TIMER_INTERVAL, min(int(to_number(value)), 1 << 30))
        timer.update()
    def set_function(value):
        if value is not None and not isinstance(value, (LuaFunction, Builtin)):
            raise LuaError(0, _('Wrong arguments'))
        timer.function = value
        timer.update()
    def set_enabled(value):
        timer.enabled = _is_true(value)
        timer.update()
    def destroy():
        timer.stop()
        if timer in runtime.timers:
            runtime.timers.remove(timer)

    timer.object = ApiObject('Timer', {
        'interval': (lambda: timer.interval, set_interval),
        'ontimer': (lambda: timer.function, set_function),
        'enabled': (lambda: timer.enabled, set_enabled)}, {
        'setinterval': set_interval, 'getinterval': lambda: timer.interval,
        'setontimer': set_function,
        'setenabled': set_enabled, 'getenabled': lambda: timer.enabled,
        'destroy': destroy})
    runtime.timers.append(timer)
    # createTimer(owner, enabled) or createTimer(interval, function) which only runs once
    if len(arguments) >= 2 and _is_number(arguments[0]) and isinstance(arguments[1], (LuaFunction, Builtin)):
        timer.once = True
        set_interval(arguments[0])
        set_function(arguments[1])
    elif len(arguments) >= 2:
        set_enabled(arguments[1])
    return timer.object


def _make_record(runtime, entry):
    host = runtime.host
    if entry is None:
        return None
    def set_active(value):
        host.set_active(entry, _is_true(value))
    def set_value(value):
        host.set_value(entry, to_string(value))
    def set_description(value):
        host.set_description(entry, to_string(value))
    properties = {
        'active': (lambda: host.is_active(entry), set_active),
        'value': (lambda: host.get_value(entry), set_value),
        'description': (lambda: entry.description, set_description),
        'id': (lambda: to_number(entry.id), None),
        'address': (lambda: entry.address, None),
        'currentaddress': (lambda: host.get_address(entry), None),
        'count': (lambda: len(entry.children), None),
        'child': (lambda: ApiObject('Child', get_item=lambda i: _make_record(runtime, entry.children[i])
                                    if 0 <= i < len(entry.children) else None), None)}
    methods = {
        'getactive': lambda: host.is_active(entry), 'setactive': set_active,
        'getvalue': lambda: host.get_value(entry), 'setvalue': set_value,
        'getdescription': lambda: entry.description, 'setdescription': set_description,
        'getid': lambda: to_number(entry.id),
        'getaddress': lambda: entry.address,
        'disablewithoutexecute': lambda: host.disable_without_execute([entry])}
    return ApiObject('MemoryRecord', properties, methods, properties['child'][0]().get_item)


def _make_address_list(runtime):
    host = runtime.host
    def get_record(index):
        entries = host.get_entries()
        return _make_record(runtime, entries[index]) if 0 <= index < len(entries) else None
    def find(attribute, value):
        for entry in host.get_entries():
            if getattr(entry, attribute) == to_string(value):
                return _make_record(runtime, entry)
        return None
    methods = {
        'getcount': lambda: len(host.get_entries()),
        'getmemoryrecord': lambda index: get_record(int(index)),
        'getmemoryrecordbydescription': lambda text: find('description', text),
        'getmemoryrecordbyid': lambda number: find('id', number),
        'disableallwithoutexecute': lambda: host.disable_without_execute(host.get_entries())}
    return ApiObject('AddressList', {'count': (methods['getcount'], None)}, methods, get_record)


# Some tables use the window with the symbols to clear them. This is not a window, it only has the list.
def _make_symbol_window(runtime):
    host = runtime.host
    nothing = lambda *arguments: None
    window = {'visible': (lambda: False, nothing)}
    window_methods = {'show': nothing, 'hide': nothing, 'close': nothing}
    def get_item(index):
        names = host.get_symbol_names()
        if not 0 <= index < len(names):
            return None
        return ApiObject('ListItem', {'caption': (lambda: names[index], None)})
    items = ApiObject('ListItems', {'count': (lambda: len(host.get_symbol_names()), None),
                                    'item': (lambda: ApiObject('Item', get_item=get_item), None)}, None, get_item)
    list_view = ApiObject('Listview', {'items': (lambda: items, None)})
    handler = ApiObject('SymbolHandler', dict(window, listview1=(lambda: list_view, None)), window_methods)
    menu_item = ApiObject('MenuItem', {}, {'onclick': nothing, 'doclick': nothing})
    return ApiObject('MemoryViewForm', dict(window, frmsymbolhandler=(lambda: handler, None),
                                            miuserdefinedsymbols=(lambda: menu_item, None)), window_methods)


def _make_string_library(runtime):
    def to_text(value):
        if not isinstance(value, str) and not _is_number(value):
            raise LuaError(0, _('Wrong arguments'))
        return to_string(value)

    def get_range(text, start, end):
        start, end = int(start), int(end)
        size = len(text)
        start = max(1, size + start + 1) if start < 0 else max(1, start)
        end = size + end + 1 if end < 0 else min(end, size)
        return start - 1, max(end, start - 1)

    def sub(text, start=1, end=-1):
        start, end = get_range(to_text(text), start, end)
        return to_text(text)[start:end]

    def rep(text, count, separator=''):
        text, count = to_text(text), max(0, int(count))
        runtime.check_size((len(text) + len(separator)) * count)
        return separator.join([text] * count)

    def byte(text, start=1, end=None):
        start, end = get_range(to_text(text), start, start if end is None else end)
        return [ord(i) for i in to_text(text)[start:end]]

    def format_text(text, *arguments):
        arguments = list(arguments)
        def replace(match):
            flags, width, precision, kind = match.groups()
            if kind == '%':
                return '%'
            if not arguments:
                raise LuaError(0, _('Wrong arguments'))
            value = arguments.pop(0)
            spec = '%' + flags + width + (precision or '')
            if kind == 's':
                return (spec + 's') % (to_string(value),)
            if kind == 'q':
                return '"%s"' % (to_string(value).replace('\\', '\\\\').replace('"', '\\"'),)
            if kind == 'c':
                return chr(int(value) & 255)
            if kind in 'diuxXo':
                number = runtime._to_int(0, value)
                return (spec + ('d' if kind in 'iu' else kind)) % (number if kind in 'di' else number % (1 << 64),)
            return (spec + kind) % (float(to_number(value)),)
        result = re.sub(r'%([-+ #0]*)(\d{0,2})(\.\d{0,2})?([a-zA-Z%])', lambda m: replace(m)
                        if m.group(4) in 'diuxXoeEfgGcsq%' else to_string(None), to_text(text))
        runtime.check_size(len(result))
        return result

    def find(text, pattern, start=1, plain=False):
        text, pattern = to_text(text), to_text(pattern)
        first = get_range(text, start, -1)[0]
        if first > len(text):
            return None
        if _is_true(plain):
            pos = text.find(pattern, first)
            return None if pos < 0 else [pos + 1, pos + len(pattern)]
        matcher = _Matcher(runtime, text, pattern)
        found = matcher.search(first)
        if found is None:
            return None
        return [found[0] + 1, found[1]] + [matcher.get_capture(i) for i in range(len(matcher.captures))]

    def match(text, pattern, start=1):
        text = to_text(text)
        matcher = _Matcher(runtime, text, to_text(pattern))
        found = matcher.search(get_range(text, start, -1)[0])
        return None if found is None else matcher.get_captures(*found)

    def iterate(text, pattern):
        pos = 0
        while pos <= len(text):
            matcher = _Matcher(runtime, text, pattern)
            found = matcher.search(pos)
            if found is None:
                return
            yield found, matcher.get_captures(*found)
            pos = found[1] if found[1] > found[0] else found[1] + 1

    def gmatch(text, pattern):
        results = iterate(to_text(text), to_text(pattern))
        return Builtin(lambda *_arguments: next(results, (None, [None]))[1])

    def gsub(text, pattern, replacement, limit=None):
        text = to_text(text)
        result = ''
        pos = count = 0
        for (start, end), captures in iterate(text, to_text(pattern)):
            if limit is not None and count >= limit:
                break
            count += 1
            if isinstance(replacement, LuaTable):
                value = replacement.get(captures[0])
            elif isinstance(replacement, (LuaFunction, Builtin)):
                value = (runtime._call(0, replacement, captures) or [None])[0]
            else:
                def expand(m):
                    if m.group(1) == '0':
                        return text[start:end]
                    return to_string(captures[int(m.group(1)) - 1]) if m.group(1).isdigit() else m.group(1)
                value = re.sub(r'%(.)', expand, to_text(replacement), flags=re.DOTALL)
            result += text[pos:start] + (to_string(value) if _is_true(value) else text[start:end])
            runtime.check_size(len(result))
            pos = end
        return [result + text[pos:], count]

    return {'sub': sub, 'rep': rep, 'byte': byte, 'format': format_text, 'find': find, 'match': match,
            'gmatch': gmatch, 'gsub': gsub,
            'len': lambda text: len(to_text(text)), 'upper': lambda text: to_text(text).upper(),
            'lower': lambda text: to_text(text).lower(), 'reverse': lambda text: to_text(text)[::-1],
            'char': lambda *codes: ''.join(chr(int(i) & 255) for i in codes)}


def _make_math_library():
    import random
    def number(value):
        value = to_number(value)
        if value is None:
            raise LuaError(0, _('This needs a number'))
        return value
    def wrap(function):
        return lambda *arguments: function(*(number(i) for i in arguments))
    def get_random(low=None, high=None):
        if low is None:
            return random.random()
        return random.randint(1, int(low)) if high is None else random.randint(int(low), int(high))
    def to_integer(value):
        value = to_number(value)
        return int(value) if value is not None and float(value).is_integer() else None
    result = {name: wrap(getattr(math, name)) for name in ('sin', 'cos', 'tan', 'asin', 'acos', 'atan', 'exp', 'log',
                                                           'sqrt', 'fmod')}
    result.update({'floor': wrap(math.floor), 'ceil': wrap(math.ceil), 'abs': wrap(abs), 'pow': wrap(math.pow),
                   'max': wrap(lambda *i: max(i)), 'min': wrap(lambda *i: min(i)), 'random': get_random,
                   'randomseed': lambda *arguments: None, 'tointeger': to_integer,
                   'modf': wrap(lambda value: [float(math.trunc(value)), math.fmod(value, 1)])})
    return result


def _make_table_library(runtime):
    import functools
    def insert(table, *arguments):
        size = table.length()
        runtime.check_size(1)
        if len(arguments) == 1:
            table.set(size + 1, arguments[0])
            return None
        pos, value = int(arguments[0]), arguments[1]
        if not 1 <= pos <= size + 1:
            raise LuaError(0, _('Wrong arguments'))
        runtime.count_step(0, size + 1 - pos)
        for i in range(size, pos - 1, -1):
            table.set(i + 1, table.get(i))
        table.set(pos, value)
        return None
    def remove(table, pos=None):
        size = table.length()
        pos = size if pos is None else int(pos)
        value = table.get(pos)
        if 1 <= pos <= size:
            runtime.count_step(0, size - pos)
            for i in range(pos, size):
                table.set(i, table.get(i + 1))
            table.set(size, None)
        return value
    def concat(table, separator='', start=1, end=None):
        values = table.to_list()[int(start) - 1:None if end is None else int(end)]
        if not all(isinstance(i, str) or _is_number(i) for i in values):
            raise LuaError(0, _('Wrong arguments'))
        values = [to_string(i) for i in values]
        runtime.check_size(sum(map(len, values)) + len(separator) * len(values))
        return separator.join(values)
    def sort(table, function=None):
        def is_less(a, b):
            if function is None:
                return runtime._binary(0, '<', a, b)
            return _is_true((runtime._call(0, function, [a, b]) or [None])[0])
        values = table.to_list()
        runtime.count_step(0, len(values))
        values.sort(key=functools.cmp_to_key(lambda a, b: -1 if is_less(a, b) else int(is_less(b, a))))
        for i, value in enumerate(values, 1):
            table.set(i, value)
        return None
    def unpack(table, start=1, end=None):
        start, end = int(start), table.length() if end is None else int(end)
        runtime.count_step(0, max(0, end - start))
        return [table.get(i) for i in range(start, end + 1)]
    return {'insert': insert, 'remove': remove, 'concat': concat, 'sort': sort, 'unpack': unpack,
            'pack': lambda *values: LuaTable(values)}


def _make_api(runtime):
    host = runtime.host

    # Basic functions

    def lua_assert(*arguments):
        if not arguments or not _is_true(arguments[0]):
            raise LuaError(0, to_string(arguments[1]) if len(arguments) > 1 else 'assertion failed!')
        return list(arguments)
    def lua_error(message=None, _level=None):
        raise LuaError(0, to_string(message))
    def lua_pcall(function, *arguments):
        depth = runtime.depth
        try:
            return [True] + runtime._call(0, function, list(arguments))
        except LuaLimitError:
            raise
        except LuaError as e:
            runtime.depth = depth
            return [False, e.message]
    def lua_pairs(table):
        if not isinstance(table, LuaTable):
            raise LuaError(0, _('Wrong arguments'))
        items = iter(table.pairs())
        runtime.count_step(0, len(table.items) // 10)
        return Builtin(lambda *_arguments: list(next(items, (None, None))))
    def lua_ipairs(table):
        def step(_state, index):
            value = table.get(index + 1)
            return None if value is None else [index + 1, value]
        if not isinstance(table, LuaTable):
            raise LuaError(0, _('Wrong arguments'))
        return [Builtin(step), table, 0]
    def lua_next(table, key=None):
        pairs = table.pairs()
        runtime.count_step(0, len(pairs) // 10)
        if key is None:
            return list(pairs[0]) if pairs else None
        for i, (other, _value) in enumerate(pairs):
            if _is_equal(other, key):
                return list(pairs[i + 1]) if i + 1 < len(pairs) else None
        return None
    def lua_select(index, *arguments):
        return len(arguments) if index == '#' else list(arguments[int(index) - 1:] if index > 0 else arguments[int(index):])
    def lua_tonumber(value=None, base=None):
        if base is None:
            return to_number(value)
        try:
            return _wrap(int(to_string(value).strip(), int(base)))
        except ValueError:
            return None

    # Memory. An address is a number or an expression.

    def to_address(value):
        if isinstance(value, str):
            return host.get_target().evaluate(value, allow_null=True) # scripts compare the result with 0
        return runtime._to_int(0, value) % (1 << 64)
    def read(size, unpack):
        def function(address, is_signed=None):
            try:
                data = host.get_target().read(to_address(address), size)
            except LuaError:
                raise
            except TargetError:
                data = None
            return None if data is None else unpack(data, is_signed)
        return function
    def unpack_int(data, is_signed):
        return _wrap(int.from_bytes(data, 'little', signed=_is_true(is_signed)))
    def write(size, pack):
        def function(address, value):
            return host.write_memory(to_address(address), pack(size, value))
        return function
    def pack_int(size, value):
        return (runtime._to_int(0, value) % (1 << 8 * size)).to_bytes(size, 'little')
    def pointer_size():
        return host.get_target().pointer_size
    def read_bytes(address, count=1, as_table=False):
        count = int(count)
        if not 0 < count <= MAX_READ_SIZE:
            raise LuaError(0, _('Wrong arguments'))
        runtime.count_step(0, count // 10)
        data = host.get_target().read(to_address(address), count)
        if data is None:
            return None
        return LuaTable(data) if _is_true(as_table) else list(data)
    def write_bytes(address, *values):
        if len(values) == 1 and isinstance(values[0], LuaTable):
            values = values[0].to_list()
        return host.write_memory(to_address(address), bytes(int(i) & 255 for i in values))
    def read_string(address, size=50, is_wide=False):
        size = min(max(0, int(size)), MAX_READ_SIZE)
        address = to_address(address)
        target = host.get_target()
        data = target.read(address, size)
        while data is None and size > 1: # it can be at the end of a region
            size //= 2
            data = target.read(address, size)
        if data is None:
            return None
        text = data.decode('utf-16-le' if _is_true(is_wide) else 'utf-8', 'replace')
        return text.split('\0')[0]
    def write_string(address, text, is_wide=False):
        return host.write_memory(to_address(address), to_string(text).encode('utf-16-le' if _is_true(is_wide) else 'utf-8'))
    def get_address(text, _is_local=None):
        return _wrap(to_address(text))
    def get_address_safe(text, _is_local=None):
        try:
            return _wrap(to_address(text))
        except TargetError:
            return None
    def auto_assemble(text, *_arguments):
        try:
            host.auto_assemble(to_string(text))
        except TargetError as e:
            return [False, str(e)]
        return True
    def register_symbol(name, address, _do_not_save=None):
        host.get_target().register_symbol(to_string(name), to_address(address))
    def open_process(process):
        if isinstance(process, str) and to_number(process) is None:
            process = host.find_process(process)
            if process is None:
                return False
        return host.open_process(int(to_number(process)))
    def bit_function(operator):
        return lambda a, b: runtime._binary(0, operator, a, b)

    float_reader = lambda kind: lambda data, _signed: struct.unpack(kind, data)[0]
    float_writer = lambda kind: lambda _size, value: struct.pack(kind, float(to_number(value)))
    functions = {
        'assert': lua_assert, 'error': lua_error, 'pcall': lua_pcall, 'pairs': lua_pairs, 'ipairs': lua_ipairs,
        'next': lua_next, 'select': lua_select, 'tonumber': lua_tonumber,
        'tostring': lambda value=None: to_string(value), 'type': lambda value=None: type_name(value),
        'print': lambda *values: host.print_text('\t'.join(to_string(i) for i in values)),
        'bAnd': bit_function('&'), 'bOr': bit_function('|'), 'bXor': bit_function('~'),
        'bShl': bit_function('<<'), 'bShr': bit_function('>>'), 'bNot': lambda value: runtime._unary(0, '~', value),
        'inMainThread': lambda: True, 'getCheatEngineVersion': lambda: 7.5,
        'targetIs64Bit': lambda: host.get_target().is_64bit,
        'synchronize': lambda function, *arguments: runtime._call(0, function, list(arguments)),

        'showMessage': lambda text='': host.show_message(to_string(text)),
        'getMainForm': lambda: ApiObject('MainForm'),
        'getMemoryViewForm': lambda: _make_symbol_window(runtime),
        'getAddressList': lambda: _make_address_list(runtime),
        'createTimer': lambda *arguments: _make_timer(runtime, *arguments),

        'getOpenedProcessID': host.get_pid,
        'getProcessIDFromProcessName': lambda name: host.find_process(to_string(name)),
        'openProcess': open_process,

        'getAddress': get_address, 'getAddressSafe': get_address_safe,
        'registerSymbol': register_symbol,
        'unregisterSymbol': lambda name: host.get_target().unregister_symbol(to_string(name)),
        'reinitializeSymbolhandler': lambda *arguments: host.get_target().refresh(),
        'autoAssemble': auto_assemble,

        'readByte': read(1, unpack_int), 'readShortInteger': read(1, unpack_int),
        'readSmallInteger': read(2, unpack_int), 'readInteger': read(4, unpack_int), 'readQword': read(8, unpack_int),
        'readPointer': lambda address: read(pointer_size(), unpack_int)(address),
        'readFloat': read(4, float_reader('<f')), 'readDouble': read(8, float_reader('<d')),
        'readBytes': read_bytes, 'readString': read_string,
        'writeByte': write(1, pack_int), 'writeShortInteger': write(1, pack_int),
        'writeSmallInteger': write(2, pack_int), 'writeInteger': write(4, pack_int), 'writeQword': write(8, pack_int),
        'writePointer': lambda address, value: write(pointer_size(), pack_int)(address, value),
        'writeFloat': write(4, float_writer('<f')), 'writeDouble': write(8, float_writer('<d')),
        'writeBytes': write_bytes, 'writeString': write_string}

    api = {name: Builtin(function) for name, function in functions.items()}
    for name, library in (('string', _make_string_library(runtime)), ('math', _make_math_library()),
                          ('table', _make_table_library(runtime))):
        api[name] = LuaTable()
        api[name].items = {key: Builtin(function) for key, function in library.items()}
    api['math'].items.update({'pi': math.pi, 'huge': math.inf, 'maxinteger': (1 << 63) - 1, 'mininteger': -1 << 63})
    api['unpack'] = api['table'].items['unpack']
    api['AddressList'] = _make_address_list(runtime)
    api['syntaxcheck'] = False
    return api
