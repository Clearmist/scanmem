"""
    The process that the scripts and addresses of cheat tables apply to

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

import os
import re
import struct

import disasm

# flags of mmap()
PROT_READ = 1
PROT_WRITE = 2
PROT_EXEC = 4

READ_SIZE = 16 << 20 # bytes that are searched at a time
FALLBACK_READ_SIZE = 1 << 16
MAX_EXPRESSION_DEPTH = 50


class TargetError(Exception):
    """
    An error that is shown to the user

    unsupported: names that a script uses although Game Conqueror does not have them
    line: number of the line in the script, or 0
    """
    unsupported = ()
    line = 0


# Read the memory regions of a process, raise OSError if that is not possible
def read_maps(pid):
    maps = []
    with open('/proc/%d/maps' % (pid,), errors='surrogateescape') as f:
        for line in f:
            info = line.split(' ', 5)
            start, end = (int(i, 16) for i in info[0].split('-'))
            maps.append({'start_addr': start,
                         'end_addr': end,
                         'size': end - start,
                         'flags': info[1],
                         'offset': info[2],
                         'dev': info[3],
                         'inode': int(info[4]),
                         'pathname': info[5].lstrip() if len(info) == 6 else ''}) # don't use strip
    return maps


# Address expressions, in the syntax of Cheat Engine. Numbers are hexadecimal.
# Names of files can have any of ' -', but must have a known extension then.
REGEX_TERM = re.compile(r'''\s*(?:
    (?P<cast>\((?:int|float|double)\)\s*-?[\d.]+(?:e[+-]?\d+)?) |
    "(?P<quoted>[^"]*)" |
    (?P<file>[\w.]+?(?:[ -][\w.]+?)*\.(?:exe|dll|so(?:\.\d+)*)(?:[!.][\w@?$]+)?(?![\w.])) |
    (?P<word>[$\#]?[\w.@?!$~&]+) |
    (?P<operator>[-+*()\[\]])
    )\s*''', re.VERBOSE | re.IGNORECASE)
REGEX_HEX = re.compile(r'(?:0x|\$)?([0-9a-f]+)$', re.IGNORECASE)


# Return the value of a number, or None if the text is not one
def parse_number(text):
    match = REGEX_HEX.match(text)
    if match:
        return int(match.group(1), 16)
    if re.match(r'#\d+$', text):
        return int(text[1:])
    return None


# Return the value of e.g. '(int)12' or '(float)1.5'. A float gives its bits in memory.
def parse_cast(text):
    kind, number = re.match(r'\((\w+)\)\s*(.*)', text).groups()
    try:
        if kind.lower() == 'int':
            return int(number)
        if kind.lower() == 'float':
            return struct.unpack('<I', struct.pack('<f', float(number)))[0]
        return struct.unpack('<Q', struct.pack('<d', float(number)))[0]
    except (ValueError, OverflowError):
        raise TargetError(_('Bad value: %s') % (text,)) from None


# Return a list of (kind, text)
def tokenize_expression(text):
    tokens = []
    pos = 0
    while pos < len(text):
        match = REGEX_TERM.match(text, pos)
        if not match or match.end() == pos:
            raise TargetError(_('Bad address: %s') % (text,))
        kind = match.lastgroup
        tokens.append((kind, match.group(kind)))
        pos = match.end()
    return tokens


def is_module_address(text):
    """
    Is this a place in a file such as 'game.dll+1A2B' or '"game"+1A2B'?

    Names without a known extension need quotes, since they could also be symbols of a script.
    """
    try:
        tokens = tokenize_expression(text)
    except TargetError:
        return False
    return (len(tokens) == 3 and tokens[0][0] in ('file', 'quoted') and tokens[1] == ('operator', '+')
            and tokens[2][0] == 'word' and parse_number(tokens[2][1]) is not None)


def is_plain_offset(text):
    """
    Is this a number such as '2C' or '-10', which does not need the symbols of a script?
    """
    return re.fullmatch(r'[+-]?\s*(0x)?[0-9a-f]+', text.strip(), re.IGNORECASE) is not None


def upper_numbers(text):
    """
    Returns an expression with its hexadecimal numbers in upper case. Names keep their case.

    The expression may be incomplete.
    """
    result = ''
    pos = 0
    while pos < len(text):
        match = REGEX_TERM.match(text, pos)
        if not match or match.end() == pos:
            break
        term = match.group()
        number = REGEX_HEX.match(match.group('word') or '')
        if number:
            start, end = (match.start('word') - pos + i for i in number.span(1))
            term = term[:start] + term[start:end].upper() + term[end:]
        result += term
        pos = match.end()
    return result + text[pos:]


def has_bad_module_offset(text):
    """
    Is there something else than a hexadecimal number after the '+' in e.g. 'game.dll+1A2B'?

    The number may be incomplete.
    """
    pos = 0
    previous = [None, None] # kinds of the last two terms, or '+'
    while pos < len(text):
        match = REGEX_TERM.match(text, pos)
        if not match or match.end() == pos:
            return previous == ['file', '+']
        kind = match.lastgroup
        term = match.group(kind)
        if previous == ['file', '+'] and kind != 'operator' and not re.fullmatch(r'(0x)?[0-9a-f]*', term, re.I):
            return True
        previous = [previous[1], '+' if term == '+' else kind]
        pos = match.end()
    return False


def has_bad_offset_character(text):
    """
    Is there a character that cannot be part of numbers and symbols, which are separated by commas?
    """
    return re.search(r'[^\w.@?!$~&#"+\-*()\[\],\s]', text) is not None


def is_pointer(address, offsets):
    """
    Does this expression read a pointer, or is it only a number or a place in a file?
    """
    return bool(offsets) or '[' in address


def format_pointer(address, offsets):
    """
    Returns a single expression such as '[game.exe+1A2B]+2C' for an address with offsets
    """
    for offset in reversed(offsets):
        address = '[%s]%s%s' % (address, '' if offset.startswith(('+', '-')) else '+', offset)
    return address


def add_to_expression(text, number):
    """
    Adds a number to an expression: 'game.exe+1A' and 6 give 'game.exe+20'
    """
    if number == 0:
        return text
    if is_plain_offset(text):
        return '%X' % (int(re.sub(r'\s', '', text), 16) + number,)
    # change the number at the end if there is one
    match = re.fullmatch(r'([^(]*[\w\]"])\s*([+-])\s*((?:0x)?[0-9a-f]+)', text.strip(), re.IGNORECASE)
    if match:
        text = match.group(1)
        number += int(match.group(2) + match.group(3), 16)
    return '%s%s%X' % (text, '-' if number < 0 else '+', abs(number))


class BaseAddress():
    """
    The address of an entry, which other addresses near it can be based on

    current_address: where it was when its memory was shown
    region: (start, end) of the memory that it was in
    """
    def __init__(self, address, offsets, current_address, region):
        self.address = address
        self.offsets = list(offsets)
        self.current_address = current_address
        self.region = region
        self.is_pointer = is_pointer(address, offsets)

    # memory in another region was not allocated together with this one
    def is_near(self, address):
        return self.region[0] <= address < self.region[1]

    # Return the expression and the offsets that lead to another address
    def move(self, address):
        distance = address - self.current_address
        if self.offsets:
            # the first one is added last, see Target.evaluate
            return self.address, [add_to_expression(self.offsets[0], distance)] + self.offsets[1:]
        return add_to_expression(self.address, distance), []


class ExpressionParser():
    """
    Evaluates an address such as '[game.dll+123]+18'

    get_name: function that returns the value of a name, or raises TargetError
    read_pointer: function that returns the pointer at an address, or raises TargetError
    """
    def __init__(self, get_name, read_pointer):
        self.get_name = get_name
        self.read_pointer = read_pointer

    def evaluate(self, text):
        self.text = text
        self.tokens = tokenize_expression(text)
        self.pos = 0
        value = self._parse_sum(0)
        if self.pos != len(self.tokens):
            self._fail()
        return value

    def _fail(self):
        raise TargetError(_('Bad address: %s') % (self.text,))

    def _accept(self, *operators):
        if self.pos < len(self.tokens) and self.tokens[self.pos][0] == 'operator' \
                and self.tokens[self.pos][1] in operators:
            self.pos += 1
            return self.tokens[self.pos - 1][1]
        return None

    def _parse_sum(self, depth):
        if depth > MAX_EXPRESSION_DEPTH:
            self._fail()
        sign = -1 if self._accept('-', '+') == '-' else 1
        value = sign * self._parse_product(depth)
        while True:
            operator = self._accept('+', '-')
            if not operator:
                return value
            value += self._parse_product(depth) * (1 if operator == '+' else -1)

    def _parse_product(self, depth):
        value = self._parse_term(depth)
        while self._accept('*'):
            value *= self._parse_term(depth)
        return value

    def _parse_term(self, depth):
        bracket = self._accept('[', '(')
        if bracket:
            value = self._parse_sum(depth + 1)
            if not self._accept(']' if bracket == '[' else ')'):
                self._fail()
            return self.read_pointer(value) if bracket == '[' else value
        if self.pos >= len(self.tokens) or self.tokens[self.pos][0] == 'operator':
            self._fail()
        kind, text = self.tokens[self.pos]
        self.pos += 1
        if kind == 'cast':
            return parse_cast(text)
        number = parse_number(text) if kind == 'word' else None
        return self.get_name(text) if number is None else number


class Pattern():
    """
    An array of bytes to search for, e.g. '48 8B ?? 05' or '4? 8B'
    """
    def __init__(self, text):
        digits = ''
        for token in text.split():
            # one wildcard stands for the whole byte
            digits += '??' if token in ('?', '*', 'x', 'X') else token.replace('*', '?')
        if not digits or len(digits) % 2 or re.search(r'[^0-9a-fA-F?]', digits):
            raise TargetError(_('Bad array of bytes: %s') % (text,))
        self.size = len(digits) // 2
        regex = b''
        for i in range(0, len(digits), 2):
            high, low = digits[i], digits[i + 1]
            if high == low == '?':
                regex += b'.'
            elif low == '?':
                start = int(high, 16) << 4
                regex += b'[' + re.escape(bytes([start])) + b'-' + re.escape(bytes([start + 15])) + b']'
            elif high == '?':
                regex += b'[' + b''.join(re.escape(bytes([h << 4 | int(low, 16)])) for h in range(16)) + b']'
            else:
                regex += re.escape(bytes([int(high + low, 16)]))
        self._regex = re.compile(regex, re.DOTALL)

    # return the offset of the first match, or None
    def find(self, data):
        match = self._regex.search(data)
        return match.start() if match else None

    def matches(self, data):
        return self._regex.fullmatch(data) is not None


class Target():
    """
    Access to a process, its modules, and the symbols that scripts have registered

    backend: instance of Scanmem, it is only needed to change code
    """
    RESULTS = {1: lambda: _('Code can only be changed in x86 programs on 64-bit Linux.'),
               2: lambda: _('Cannot attach to the process. Maybe it has exited, or another program is debugging it.'),
               3: lambda: _('No thread of the process can allocate memory now. Please try again.'),
               4: lambda: _('There is no free memory close enough to the code of the program.'),
               5: lambda: _('The process cannot allocate memory.'),
               6: lambda: _('The program is always executing the code to change. Please try again.'),
               7: lambda: _('The memory to change is not accessible.')}

    def __init__(self, pid, backend=None):
        self.pid = pid
        self.symbols = {} # name in lower case -> (name, address)
        self._backend = backend
        self._mem = None
        self._exports = {}
        self.refresh()

    # has to be called to see modules that were loaded later
    def refresh(self):
        try:
            self.maps = read_maps(self.pid)
        except OSError:
            self.maps = []
        self.modules = disasm.ModuleMap(self.maps, self.pid)
        main = self.modules.main
        self.is_64bit = self.modules.get_arch(main.start if main else 0) == disasm.X86_64
        self.pointer_size = 8 if self.is_64bit else 4

    def close(self):
        if self._mem is not None:
            os.close(self._mem)
            self._mem = None

    # return None if it is not readable
    def read(self, address, size):
        try:
            if self._mem is None:
                self._mem = os.open('/proc/%d/mem' % (self.pid,), os.O_RDONLY | os.O_CLOEXEC)
            data = os.pread(self._mem, size, address)
        except (OSError, OverflowError, ValueError):
            return None
        return data if len(data) == size else None

    def read_pointer(self, address):
        data = self.read(address, self.pointer_size)
        if data is None:
            raise TargetError(_('Cannot read the pointer at %X.') % (address,))
        return int.from_bytes(data, 'little')

    # Symbols

    def register_symbol(self, name, address):
        self.symbols[name.lower()] = (name, address)

    def unregister_symbol(self, name):
        self.symbols.pop(name.lower(), None)

    # Return the address of a symbol, a module, or a function of a module
    def get_name(self, name):
        if name.lower() in self.symbols:
            return self.symbols[name.lower()][1]
        if name.lower() == '$process' and self.modules.main:
            return self.modules.main.start
        module = self.modules.find_by_name(name)
        if module:
            return module.start
        # 'module.function', the extension of the module can be left out
        for match in re.finditer(r'[!.]', name):
            for extension in ('', '.dll', '.exe'):
                module = self.modules.find_by_name(name[:match.start()] + extension)
                if module:
                    address = self._get_exports(module).get(name[match.end():])
                    if address is not None:
                        return address
        raise TargetError(_('Unknown name: %s') % (name,))

    # Games set pointers to 0 while they have no object. Adding an offset to that gives no useful address.
    def _read_valid_pointer(self, address):
        pointer = self.read_pointer(address)
        if pointer == 0:
            raise TargetError(_('The pointer at %X is empty.') % (address,))
        return pointer

    # offsets: the innermost pointer is the last one, as in the files of Cheat Engine
    # allow_null: a pointer that is 0 is used like any other number instead of raising TargetError
    def evaluate(self, text, offsets=(), allow_null=False):
        read_pointer = self.read_pointer if allow_null else self._read_valid_pointer
        parser = ExpressionParser(self.get_name, read_pointer)
        address = parser.evaluate(text)
        for offset in reversed(offsets):
            address = read_pointer(address) + parser.evaluate(offset)
        return address % (1 << 8 * self.pointer_size)

    def get_module_address(self, address):
        """
        Returns an expression that finds the address again after a restart, e.g. 'game.exe+1A2B',
        or None if the address does not belong to a program or library
        """
        module = self.modules.find(address)
        if module is None or not self.modules.has_code(module) or not module.name.isprintable():
            return None
        for name in (module.name, '"%s"' % (module.name,)):
            text = '%s+%X' % (name, address - module.start)
            try:
                # another file or a symbol can have the same name
                if is_module_address(text) and self.evaluate(text) == address:
                    return text
            except TargetError:
                pass
        return None

    # the functions of a Windows library
    def _get_exports(self, module):
        if module.start in self._exports:
            return self._exports[module.start]
        exports = {}
        try:
            header = self.read(module.start, 4096)
            pe_offset = struct.unpack_from('<I', header, 60)[0]
            if header[:2] == b'MZ' and header[pe_offset:pe_offset + 4] == b'PE\0\0':
                is_pe64 = struct.unpack_from('<H', header, pe_offset + 24)[0] == 0x20b
                directory = struct.unpack_from('<I', header, pe_offset + 24 + (112 if is_pe64 else 96))[0]
                counts = struct.unpack('<5I', self.read(module.start + directory + 20, 20)) if directory else (0, 0)
                if 0 < counts[1] < 1 << 20 and counts[0] < 1 << 20:
                    functions, names, ordinals = (module.start + i for i in counts[2:])
                    functions = struct.unpack('<%dI' % counts[0], self.read(functions, 4 * counts[0]))
                    names = struct.unpack('<%dI' % counts[1], self.read(names, 4 * counts[1]))
                    ordinals = struct.unpack('<%dH' % counts[1], self.read(ordinals, 2 * counts[1]))
                    # the names are close to each other
                    first = min(names)
                    text = self.read(module.start + first, max(names) - first + 1)
                    text += self.read(module.start + max(names) + 1, 64) or b'\0'
                    for name, ordinal in zip(names, ordinals):
                        name = text[name - first:text.index(b'\0', name - first)]
                        exports[name.decode('ascii', 'replace')] = module.start + functions[ordinal]
        except (TypeError, IndexError, ValueError, struct.error):
            pass # not loaded completely, or damaged
        self._exports[module.start] = exports
        return exports

    # Arrays of bytes

    # yield (address, data) of all readable memory in a range
    def _read_range(self, start, end, overlap):
        # join regions that belong together, a match can be in two of them
        ranges = []
        for region in self.maps:
            if (region['flags'][0] != 'r' or region['end_addr'] <= start or region['start_addr'] >= end
                    or region['pathname'].startswith(('/dev/', '[v'))): # reading devices can have side effects
                continue
            if ranges and ranges[-1][1] == region['start_addr']:
                ranges[-1][1] = region['end_addr']
            else:
                ranges.append([region['start_addr'], region['end_addr']])
        for range_start, range_end in ranges:
            pos = max(range_start, start)
            range_end = min(range_end, end)
            while pos < range_end:
                size = min(READ_SIZE + overlap, range_end - pos)
                data = self.read(pos, size)
                if data:
                    yield pos, data
                else: # some pages cannot be read, e.g. those after the end of a file
                    for part in range(pos, pos + size, FALLBACK_READ_SIZE):
                        data = self.read(part, min(FALLBACK_READ_SIZE + overlap, range_end - part)) or \
                               self.read(part, min(FALLBACK_READ_SIZE, range_end - part))
                        if data:
                            yield part, data
                pos += READ_SIZE

    def find_patterns(self, patterns, start=0, end=1 << 47):
        """
        Returns a list with the lowest address of each Pattern, or None if there is none
        """
        found = [None] * len(patterns)
        missing = set(range(len(patterns)))
        if not patterns:
            return found
        for address, data in self._read_range(start, end, max(p.size for p in patterns) - 1):
            for i in list(missing):
                offset = patterns[i].find(data)
                if offset is not None:
                    found[i] = address + offset
                    missing.remove(i)
            if not missing:
                break
        return found

    # return (start, end)
    def get_module_range(self, name):
        module = self.modules.find_by_name(name)
        if module is None and name.lower() == '$process':
            module = self.modules.main
        if module is None:
            try: # any address in the module
                module = self.modules.find(self.evaluate(name))
            except TargetError:
                pass
        if module is None:
            raise TargetError(_('The program has not loaded %s.') % (name,))
        return module.start, self.modules.get_end(module)

    # Changes

    def _check(self, result):
        if result != 0:
            raise TargetError(self.RESULTS[result]())

    def alloc(self, size, near=0, prot=PROT_READ | PROT_WRITE | PROT_EXEC):
        result, address = self._backend.target_alloc(self.pid, near, 0 if self.is_64bit else 1 << 32, size, prot)
        self._check(result)
        return address

    # Memory that is still in use is not freed. That is no problem, it is not much.
    def free(self, address, size):
        self._backend.target_free(self.pid, address, size)

    def protect(self, address, size, prot):
        self._check(self._backend.target_protect(self.pid, address, size, prot))

    # blocks: list of (address, bytes), either all are written or none
    def patch(self, blocks):
        if blocks:
            self._check(self._backend.target_patch(self.pid, blocks))
