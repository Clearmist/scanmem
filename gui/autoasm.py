"""
    Auto assembler scripts of Cheat Engine: they change the code of a running program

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

import re

import disasm
from target import (ExpressionParser, Pattern, TargetError, tokenize_expression,
                    PROT_READ, PROT_WRITE, PROT_EXEC)
from x86asm import Assembler, UnresolvedName, split_operands

MAX_PASSES = 20
MAX_DATA_SIZE = 16 << 20 # for one instruction such as `align` or `readmem`
ALLOC_ALIGNMENT = 16
# allocations share memory if their preferred addresses are not further apart
MAX_NEAR_DISTANCE = 1 << 30

DATA_SIZES = {'db': 1, 'dw': 2, 'dd': 4, 'dq': 8}
RESERVE_SIZES = {'resb': 1, 'resw': 2, 'resd': 4, 'resq': 8}
# multi-byte instructions that do nothing, from the manuals of Intel and AMD
NOPS = [b'', b'\x90', b'\x66\x90', b'\x0f\x1f\x00', b'\x0f\x1f\x40\x00', b'\x0f\x1f\x44\x00\x00',
        b'\x66\x0f\x1f\x44\x00\x00', b'\x0f\x1f\x80\x00\x00\x00\x00', b'\x0f\x1f\x84\x00\x00\x00\x00\x00',
        b'\x66\x0f\x1f\x84\x00\x00\x00\x00\x00']
ALLOC_PROTECTIONS = {'alloc': PROT_READ | PROT_WRITE | PROT_EXEC,
                     'allocnx': PROT_READ | PROT_WRITE,
                     'allocxo': PROT_READ | PROT_EXEC,
                     'globalalloc': PROT_READ | PROT_WRITE | PROT_EXEC}
SCANS = {'aobscan': 2, 'aobscanmodule': 3, 'aobscanregion': 4}
UNSUPPORTED = {'createthread', 'createthreadandwait', 'loadlibrary', 'include', 'loadbinary', 'kalloc',
               'sharedalloc', 'aobscanex', 'registersymbolex'}

REGEX_SECTION = re.compile(r'\s*\[(enable|disable)\]\s*$', re.IGNORECASE)
REGEX_DIRECTIVE = re.compile(r'\s*\{\$(\w+)[^}]*\}\s*$')
REGEX_CALL = re.compile(r'(\w+)\s*\((.*)\)\s*;?\s*$')
REGEX_NAME = re.compile(r'[A-Za-z_@?!][\w@?!$.]*$')
REGEX_DATA = re.compile(r'''\s*(?:'([^']*)'|"([^"]*)"|((?:\((?:int|float|double)\)\s*)?[^\s,'"]+))\s*,?''', re.IGNORECASE)


class ScriptError(TargetError):
    def __init__(self, line, message, unsupported=()):
        super().__init__(_('Line %d: %s') % (line, message))
        self.line = line
        self.unsupported = unsupported


# What a script has left in the process, which is needed to disable it
class ScriptState():
    def __init__(self):
        self.allocations = {} # name in lower case -> address
        self.blocks = []      # (address, size, set of names)
        self.symbols = []
        self.local_names = set() # that were not registered


# Preparation of the text

# Only these directives have a meaning in Lua code. Others can be a part of its texts,
# e.g. of a script for autoAssemble.
def _ends_lua(directive):
    return directive.group(1).lower() in ('asm', 'lua')


# Remove comments but keep the line numbers. Returns a list of (line number, text).
def _get_lines(text):
    result = []
    in_lua = False
    comment_end = None
    for number, line in enumerate(text.replace('\r\n', '\n').replace('\r', '\n').split('\n'), 1):
        directive = REGEX_DIRECTIVE.match(line) if comment_end is None else None
        if directive and in_lua and not _ends_lua(directive):
            directive = None
        if directive:
            in_lua = directive.group(1).lower() == 'lua'
        if directive or (in_lua and not REGEX_SECTION.match(line)):
            result.append((number, line.rstrip()))
            continue
        new = ''
        quote = None
        pos = 0
        while pos < len(line):
            if comment_end:
                end = line.find(comment_end, pos)
                if end < 0:
                    break
                pos = end + len(comment_end)
                comment_end = None
                new += ' '
                continue
            char = line[pos]
            if quote:
                quote = None if char == quote else quote
            elif char in '"\'':
                quote = char
            elif line.startswith('//', pos):
                break
            elif line.startswith('/*', pos):
                comment_end = '*/'
                pos += 2
                continue
            elif char == '{':
                comment_end = '}'
                pos += 1
                continue
            new += char
            pos += 1
        result.append((number, new.strip()))
    return result


# Returns the lines of 'enable' or 'disable'. Lines before the sections belong to both.
def _get_section(lines, wanted):
    section = None
    seen = set()
    result = []
    for number, text in lines:
        match = REGEX_SECTION.match(text)
        if match:
            section = match.group(1).lower()
            if section in seen:
                raise ScriptError(number, _('There is more than one section %s') % ('[%s]' % (section.upper(),),))
            seen.add(section)
        elif section in (None, wanted):
            result.append((number, text))
    if wanted is not None or seen:
        for name in ('enable', 'disable'):
            if name not in seen:
                raise TargetError(_('The script has no section %s') % ('[%s]' % (name.upper(),),))
    return result


def is_script(text):
    """
    Can the script be enabled and disabled?
    """
    try:
        _get_section(_get_lines(text), 'enable')
    except TargetError:
        return False
    return True


# One line that generates bytes or changes the current address
class _Item():
    def __init__(self, number, kind, text):
        self.number = number
        self.kind = kind # 'label', 'address', 'code', or 'bytes'
        self.text = text
        self.data = None


class _Run():
    """
    One execution of a section
    """
    def __init__(self, target, state, run_lua, is_check):
        self.target = target
        self.state = state # of the last time that the script was enabled
        self.run_lua = run_lua
        self.is_check = is_check
        self.names = dict(state.allocations) # name in lower case -> address
        self.defines = {}
        self.labels = {} # name in lower case -> address, None if not known yet
        self.is_strict = False
        self.assembler = Assembler(target.is_64bit, self._resolve)
        self.expressions = ExpressionParser(self._resolve, target.read_pointer)

        self.allocations = []    # (line, name, size, near, protection)
        self.global_names = set()
        self.registered = []     # (line, name)
        self.unregistered = []
        self.deallocated = []
        self.protected = []      # (address, size)
        self.new_state = ScriptState()

    def _resolve(self, name):
        key = name.lower()
        if key in self.labels:
            if self.labels[key] is None:
                raise UnresolvedName()
            return self.labels[key]
        if key in self.names:
            return self.names[key]
        return self.target.get_name(name)

    def _evaluate(self, text):
        try:
            return self.expressions.evaluate(text) % (1 << 8 * self.target.pointer_size)
        except UnresolvedName:
            raise TargetError(_('The address of a label cannot be used here: %s') % (text,)) from None

    # Preparation

    def _expand_lua(self, lines):
        result = []
        block = None
        for number, text in lines + [(None, '{$asm}')]:
            match = REGEX_DIRECTIVE.match(text)
            if match is None or (block is not None and not _ends_lua(match)):
                (result if block is None else block).append((number, text))
                continue
            name = match.group(1).lower()
            if name == 'lua':
                block = []
                first = number
            elif name == 'asm':
                if block is not None:
                    output = self._call_lua(first, '\n'.join(i for _n, i in block), [n for n, _i in block])
                    result += [(first, i) for _n, i in _get_lines(output or '')]
                block = None
            elif name == 'strict':
                self.is_strict = True
            else:
                raise ScriptError(number, _('Game Conqueror does not support %s') % (text.strip(),), (text.strip(),))
        return result

    # line_numbers: the lines of the code in the script, unless all of it is in one line
    def _call_lua(self, number, code, line_numbers=()):
        if self.run_lua is None:
            raise ScriptError(number, _('Lua is not available here'))
        try:
            return self.run_lua(code, self.is_check)
        except ScriptError:
            raise
        except TargetError as e:
            error = ScriptError(number, str(e), e.unsupported)
            if 0 < e.line <= len(line_numbers):
                error.line = line_numbers[e.line - 1]
            raise error from None

    # remove code for the other architecture
    def _select_architecture(self, lines):
        result = []
        skipped = None
        for number, text in lines:
            match = re.match(r'\[(/?)(32|64)-bit\]$', text.strip(), re.IGNORECASE)
            if not match:
                if skipped is None:
                    result.append((number, text))
            elif match.group(1):
                skipped = None
            elif (match.group(2) == '64') != self.target.is_64bit:
                skipped = match.group(2)
        return result

    # give labels with the name @@ an unique one
    @staticmethod
    def _number_labels(lines):
        count = sum(1 for _n, text in lines if text.replace(' ', '') == '@@:')
        seen = 0
        result = []
        for number, text in lines:
            if text.replace(' ', '') == '@@:':
                seen += 1
                text = '@@%d:' % (seen,)
            elif '@' in text:
                def replace(match):
                    index = seen + (match.group(1).lower() == 'f')
                    if not 1 <= index <= count:
                        raise ScriptError(number, _('There is no label @@ for %s') % (match.group(),))
                    return '@@%d' % (index,)
                text = re.sub(r'(?<![\w@])@([fb])(?!\w)', replace, text, flags=re.IGNORECASE)
            result.append((number, text))
        return result

    # `struct` only defines the offsets of its elements
    def _parse_structs(self, lines):
        result = []
        struct = None
        for number, text in lines:
            match = re.match(r'struct\s+([\w.]+)$', text, re.IGNORECASE)
            if match and struct is None:
                struct = match.group(1)
                offset = 0
                first = number
                continue
            if struct is None:
                result.append((number, text))
                continue
            if text.lower() in ('ends', 'endstruct'):
                self.defines[struct.lower() + '_size'] = '%X' % (offset,)
                struct = None
                continue
            match = re.match(r'([\w.]+)\s*:\s*(.*)', text)
            if match:
                for name in (match.group(1), struct + '.' + match.group(1)):
                    self.defines[name.lower()] = '%X' % (offset,)
                text = match.group(2)
            size = None
            tokens = text.replace(',', ' ').split()
            for i, token in enumerate(tokens):
                if token.lower() in DATA_SIZES or token.lower() in RESERVE_SIZES:
                    size = token.lower()
                elif size in DATA_SIZES and token == '?':
                    offset += DATA_SIZES[size]
                elif size in RESERVE_SIZES and token.isdigit():
                    offset += RESERVE_SIZES[size] * int(token)
                else:
                    raise ScriptError(number, _('Bad element of a structure: %s') % (text,))
        if struct is not None:
            raise ScriptError(first, _('The structure %s has no end') % (struct,))
        return result

    def _replace_defines(self, text):
        for _i in range(10): # a definition can have others in it
            def replace(match):
                return self.defines.get(match.group().lower(), match.group())
            new = re.sub(r'(?<![\w.@?!$])[A-Za-z_@?!][\w.@?!$]*', replace, text)
            if new == text:
                break
            text = new
        return text

    # Commands

    @staticmethod
    def _split_names(text):
        return [i for i in re.split(r'[,\s]+', text) if i]

    # Sizes are decimal numbers, unlike all others
    @staticmethod
    def _parse_size(text):
        text = text.strip()
        try:
            size = int(text[1:], 16) if text.startswith('$') else int(text, 16 if text.lower().startswith('0x') else 10)
        except ValueError:
            size = 0
        if not 0 < size <= 1 << 30:
            raise TargetError(_('Bad size: %s') % (text,))
        return size

    # All searches are done first, so that other commands can use the addresses
    def _run_scans(self, lines):
        rest = []
        scans = [] # (line, name, range, pattern)
        regions = []
        for number, text in lines:
            match = REGEX_CALL.match(text)
            command = match.group(1).lower() if match else None
            if command not in SCANS:
                rest.append((number, text))
                continue
            args = [i.strip() for i in match.group(2).split(',')]
            try:
                if len(args) != SCANS[command]:
                    raise TargetError(_('Wrong number of arguments: %s') % (text,))
                pattern = Pattern(args[-1])
                if command == 'aobscanregion':
                    regions.append((number, args[0], args[1:3], pattern))
                else:
                    area = self.target.get_module_range(args[1].strip('"')) if command == 'aobscanmodule' else (0, 1 << 47)
                    scans.append((number, args[0], area, pattern))
            except TargetError as e:
                raise ScriptError(number, str(e)) from None

        missing = []
        def find(scans, area):
            for (number, name, _area, _pattern), address in zip(
                    scans, self.target.find_patterns([i[3] for i in scans], *area)):
                if address is None:
                    missing.append((number, name))
                self.names[name.lower()] = address
        for area in dict.fromkeys(i[2] for i in scans):
            find([i for i in scans if i[2] == area], area)
        for number, name, area, pattern in regions:
            if missing:
                break # one of them can be the start of the region
            try:
                find([(number, name, None, pattern)], [self._evaluate(i) for i in area])
            except TargetError as e:
                raise ScriptError(number, str(e)) from None
        if missing:
            raise ScriptError(missing[0][0], _('The program does not have the code that this script changes. Probably it is '
                                               'for another version of the program, or the code is already changed. '
                                               'Not found: %s') % (', '.join(name for _n, name in missing),))
        return rest

    # Returns False if the line is not a command
    def _run_command(self, number, text):
        match = REGEX_CALL.match(text)
        if not match:
            return False
        command, arguments = match.group(1).lower(), match.group(2).strip()
        args = [i.strip() for i in arguments.split(',')]
        def check_count(*counts):
            if len(args) not in counts or not all(args):
                raise TargetError(_('Wrong number of arguments: %s') % (text,))

        if command in UNSUPPORTED:
            raise ScriptError(number, _('Game Conqueror does not support %s') % (command,), (command,))
        if command == 'define':
            name, _comma, value = arguments.partition(',')
            if not REGEX_NAME.match(name.strip()):
                raise TargetError(_('Bad name: %s') % (name.strip(),))
            self.defines[name.strip().lower()] = value.strip()
        elif command in ALLOC_PROTECTIONS:
            check_count(2, 3)
            if not REGEX_NAME.match(args[0]):
                raise TargetError(_('Bad name: %s') % (args[0],))
            key = args[0].lower()
            if command == 'globalalloc':
                if key in self.target.symbols: # it is shared by all scripts
                    return True
                self.global_names.add(key)
            if any(i[1].lower() == key for i in self.allocations):
                raise TargetError(_('%s is defined more than once') % (args[0],))
            near = self._evaluate(args[2]) if len(args) == 3 else 0
            self.allocations.append((number, args[0], self._parse_size(args[1]), near, ALLOC_PROTECTIONS[command]))
        elif command == 'label':
            for name in self._split_names(arguments):
                if not REGEX_NAME.match(name):
                    raise TargetError(_('Bad name: %s') % (name,))
                self.labels.setdefault(name.lower(), None)
        elif command == 'registersymbol':
            self.registered += [(number, name) for name in self._split_names(arguments)]
        elif command == 'unregistersymbol':
            self.unregistered += self.state.symbols if arguments == '*' else self._split_names(arguments)
        elif command == 'dealloc':
            self.deallocated += [i.lower() for i in (self.state.allocations if arguments == '*'
                                                     else self._split_names(arguments))]
        elif command == 'assert':
            check_count(2)
            pattern = Pattern(args[1])
            data = self.target.read(self._evaluate(args[0]), pattern.size)
            if not self.is_check and (data is None or not pattern.matches(data)):
                raise TargetError(_('The memory at %s is not as expected. The script is for another version '
                                    'of the program.') % (args[0],))
        elif command == 'fullaccess':
            check_count(2, 3)
            self.protected.append((self._evaluate(args[0]), self._parse_size(args[1])))
        elif command == 'luacall':
            self._call_lua(number, arguments)
        else:
            return False
        return True

    # Get all memory at once if possible, so that jumps can reach all of it
    def _allocate(self):
        groups = [] # [near, protection, allocations]
        for allocation in self.allocations:
            _number, name, _size, near, protection = allocation
            is_global = name.lower() in self.global_names
            for group in groups:
                if group[1] == (protection, is_global) and (not near or not group[0]
                                                            or abs(group[0] - near) < MAX_NEAR_DISTANCE):
                    group[0] = group[0] or near
                    group[2].append(allocation)
                    break
            else:
                groups.append([near, (protection, is_global), [allocation]])
        main = self.target.modules.main if self.target.modules else None
        for near, (protection, is_global), allocations in groups:
            offsets = []
            total = 0
            for _number, _name, size, _near, _protection in allocations:
                offsets.append(total)
                total += -(-size // ALLOC_ALIGNMENT) * ALLOC_ALIGNMENT
            # without a preference it still should be possible to jump there from the program
            try:
                address = self.target.alloc(total, near or (main.start if main else 0), protection)
            except TargetError as e:
                raise ScriptError(allocations[0][0], str(e)) from None
            self.new_state.blocks.append((address, total, set() if is_global else {i[1].lower() for i in allocations}))
            for (_number, name, _size, _near, _protection), offset in zip(allocations, offsets):
                self.names[name.lower()] = address + offset
                if not is_global:
                    self.new_state.allocations[name.lower()] = address + offset

    # Code

    # is it the name of an address outside of the script?
    def _is_known(self, name, has_address):
        if self.is_check:
            if name.lower() in self.target.unregistered:
                return False
            return not has_address # it is not clear, but only a label needs an address before it
        try:
            self.target.get_name(name)
            return True
        except TargetError:
            return False

    def _parse_items(self, lines):
        items = []
        defined = set()
        # labels do not have to be declared
        has_address = False
        for number, text in lines:
            if text.endswith(':'):
                name = text[:-1].strip()
                if (REGEX_NAME.match(name) and name.lower() not in self.labels and name.lower() not in self.names
                        and (name.startswith('@@') or not self.is_strict)):
                    if name.startswith('@@') or not self._is_known(name, has_address):
                        self.labels[name.lower()] = None
                has_address = True
        for number, text in lines:
            if not text:
                continue
            if text.endswith(':'):
                name = text[:-1].strip()
                if name.lower() in self.labels:
                    if name.lower() in defined:
                        raise ScriptError(number, _('%s is defined more than once') % (name,))
                    defined.add(name.lower())
                    items.append(_Item(number, 'label', name.lower()))
                else:
                    items.append(_Item(number, 'address', name))
            else:
                items.append(_Item(number, 'code', text))
        missing = set(self.labels) - defined
        if missing:
            raise TargetError(_('These labels are declared but not defined: %s') % (', '.join(sorted(missing)),))
        return items

    # Returns a list of bytes, and of numbers for bytes that stay as they are
    def _parse_data(self, size, text):
        result = []
        pos = 0
        while pos < len(text):
            match = REGEX_DATA.match(text, pos)
            if not match or match.end() == pos:
                raise TargetError(_('Bad value: %s') % (text,))
            pos = match.end()
            string = match.group(1) if match.group(1) is not None else match.group(2)
            token = match.group(3)
            if string is not None:
                result.append(string.encode())
            elif re.match(r'[?*]+$', token):
                result.append(size)
            else:
                try:
                    value = self.expressions.evaluate(token)
                except UnresolvedName:
                    value = 0
                if not -(1 << (8 * size - 1)) <= value < 1 << (8 * size):
                    raise TargetError(_('%s is too bulky for %s') % (token, 'd' + 'bwdq'[[1, 2, 4, 8].index(size)]))
                result.append((value % (1 << 8 * size)).to_bytes(size, 'little'))
        return result

    def _assemble_item(self, item, address):
        text = item.text
        name, _space, rest = text.replace('\t', ' ').partition(' ')
        name = name.lower()
        if name in DATA_SIZES:
            return self._parse_data(DATA_SIZES[name], rest.strip())
        if name in RESERVE_SIZES:
            return [bytes(min(self._parse_size(rest) * RESERVE_SIZES[name], MAX_DATA_SIZE))]
        if name == 'align':
            args = rest.replace(',', ' ').split()
            size = self._evaluate(args[0]) if args else 0
            fill = self._evaluate(args[1]) if len(args) > 1 else 0
            if not 0 < size <= MAX_DATA_SIZE or not 0 <= fill < 256:
                raise TargetError(_('Bad size: %s') % (text,))
            return [bytes([fill]) * (-address % size)]
        if name == 'nop' and re.match(r'[0-9a-f]+$', rest.strip(), re.IGNORECASE):
            count = int(rest, 16)
            if count > MAX_DATA_SIZE:
                raise TargetError(_('Bad size: %s') % (text,))
            return [NOPS[9] * (count // 9) + NOPS[count % 9]]
        match = REGEX_CALL.match(text)
        command = match.group(1).lower() if match else None
        if command == 'readmem':
            if item.data is None: # the same in each pass
                args = match.group(2).rsplit(',', 1)
                if len(args) != 2:
                    raise TargetError(_('Wrong number of arguments: %s') % (text,))
                size = self._parse_size(args[1])
                if size > MAX_DATA_SIZE:
                    raise TargetError(_('Bad size: %s') % (args[1],))
                item.data = self.target.read(self._evaluate(args[0]), size)
                if item.data is None:
                    raise TargetError(_('Cannot read the memory at %s') % (args[0].strip(),))
            return [item.data]
        if command == 'reassemble':
            if item.data is None:
                item.data = self._disassemble(self._evaluate(match.group(2)))
            return [self.assembler.assemble(item.data, address)]
        if command and not Assembler.is_mnemonic(command):
            raise TargetError(_('Unknown command: %s') % (match.group(1),))

        code = self.assembler.assemble(text, address)
        # Jumps to labels that come later are long, so that the size does not depend on the distance
        if self.assembler.has_unresolved and re.match(r'(j\w+|call)\s+(?!short\b|near\b|long\b|far\b)[^\[]+$', text, re.IGNORECASE):
            if name not in ('jecxz', 'jrcxz'):
                item.text = '%s long %s' % (name, rest)
                code = self.assembler.assemble(item.text, address)
        return [code]

    # return the instruction at an address, such that it can be assembled for another one
    def _disassemble(self, address):
        disassembler = disasm.Disassembler()
        if self.is_check:
            return 'nop'
        if not disassembler.is_available():
            raise TargetError(_('reassemble needs the library capstone'))
        data = b''
        for size in range(disasm.MAX_X86_INSTRUCTION_SIZE, 0, -1): # it can be at the end of a region
            data = self.target.read(address, size)
            if data:
                break
        arch = disasm.X86_64 if self.target.is_64bit else disasm.X86_32
        found = disassembler.disassemble(arch, data or b'', address, 1)
        if not found or found[0].mnemonic == 'db':
            raise TargetError(_('Cannot read the memory at %s') % ('%X' % (address,),))
        end = address + len(found[0].data)
        def to_hex(text):
            return re.sub(r'(?<![\w.])(?:0x([0-9a-f]+)|(\d+))(?!\w)',
                          lambda m: m.group(1) or '%X' % (int(m.group(2)),), text)
        def to_absolute(match):
            sign, number = match.groups()
            return '[%X]' % (end + int(number, 0) * (1 if sign == '+' else -1),)
        operands = re.sub(r'\[rip ([+-]) (0x[0-9a-f]+|\d+)\]', to_absolute, found[0].operands)
        # keep the scale, which must not become hexadecimal, but is always a single digit anyway
        return found[0].mnemonic + ' ' + (operands if '[' in operands and operands != found[0].operands
                                          and '0x' not in operands else to_hex(operands))

    # Returns a list of [address, bytes]
    def _assemble(self, items):
        for _pass in range(MAX_PASSES):
            address = None
            blocks = []
            changed = False
            had_unresolved = False
            for item in items:
                try:
                    if item.kind == 'address':
                        try:
                            address = self.expressions.evaluate(item.text) % (1 << 8 * self.target.pointer_size)
                        except UnresolvedName:
                            had_unresolved = True
                            address = address or 0
                        blocks.append([address, b'', item.number])
                        continue
                    if address is None and item.kind == 'label':
                        raise TargetError(_('Unknown name: %s. The section [DISABLE] only knows the names that [ENABLE] '
                                            'has registered with registersymbol.') % (item.text,))
                    if address is None:
                        raise TargetError(_('There is no address for this code. Add one before it, e.g. "game.exe+123:"'))
                    if item.kind == 'label':
                        if self.labels[item.text] != address:
                            self.labels[item.text] = address
                            changed = True
                        continue
                    for part in self._assemble_item(item, address):
                        if isinstance(part, int):
                            address += part
                            blocks.append([address, b'', item.number])
                        else:
                            blocks[-1][1] += part
                            address += len(part)
                except ScriptError:
                    raise
                except TargetError as e:
                    raise ScriptError(item.number, str(e)) from None
            if not changed and not had_unresolved:
                return [i for i in blocks if i[1]]
        raise TargetError(_('The addresses of the labels depend on each other'))

    def _check_blocks(self, blocks):
        own = sorted((self.names[name.lower()], size, name) for _n, name, size, _near, _p in self.allocations)
        for address, data, number in blocks:
            for start, size, name in own:
                if start <= address < start + size:
                    if address + len(data) > start + size:
                        raise ScriptError(number, _('%s is too small, it needs %d bytes') % (
                            name, address + len(data) - start))
                    break
            else:
                if self.target.read(address, len(data)) is None:
                    raise ScriptError(number, _('The memory at %X is not accessible') % (address,))

    def run(self, lines):
        lines = self._select_architecture(self._expand_lua(lines))
        lines = self._parse_structs(self._number_labels(lines))
        try:
            lines = self._run_scans(lines)
            code = []
            for number, text in lines:
                try:
                    text = self._replace_defines(text) if not re.match(r'define\s*\(', text, re.IGNORECASE) else text
                    if not self._run_command(number, text):
                        code.append((number, text))
                except ScriptError:
                    raise
                except TargetError as e:
                    raise ScriptError(number, str(e)) from None
            self._allocate()
            blocks = self._assemble(self._parse_items(code))
            self._check_blocks(blocks)
            symbols = []
            for number, name in self.registered:
                try:
                    symbols.append((name, self._resolve(name)))
                except (TargetError, UnresolvedName):
                    raise ScriptError(number, _('Unknown name: %s') % (name,)) from None

            # from here on the process is changed
            for address, size in self.protected:
                self.target.protect(address, size, PROT_READ | PROT_WRITE | PROT_EXEC)
            self.target.patch([(address, data) for address, data, _number in blocks])
        except Exception:
            for address, size, _names in self.new_state.blocks:
                self.target.free(address, size)
            raise

        for name in self.unregistered:
            self.target.unregister_symbol(name)
        for name, address in symbols:
            self.target.register_symbol(name, address)
            self.new_state.symbols.append(name)
        for name in self.global_names:
            self.target.register_symbol(name, self.names[name])
        self.new_state.local_names = (set(self.names) | set(self.labels)) - set(self.new_state.allocations) - \
                                     {name.lower() for name in self.new_state.symbols + list(self.global_names)}
        # what several allocations share is only freed together
        for address, size, names in self.state.blocks:
            if names and names <= set(self.deallocated):
                self.target.free(address, size)
        return self.new_state


class _CheckTarget():
    """
    Stands for any process while a script is checked
    """
    def __init__(self, is_64bit):
        self.is_64bit = is_64bit
        self.pointer_size = 8 if is_64bit else 4
        self.symbols = {}
        self.modules = None
        self.unregistered = set() # names of the other section that this one does not know
        self._address = 0x10000000

    def get_name(self, name):
        # e.g. symbols of other scripts
        if name.lower() in self.symbols or name.lower() in self.unregistered or not re.match(r'[\w.$@?! -]+$', name):
            raise TargetError(_('Unknown name: %s') % (name,))
        return 0x400000

    def read(self, address, size):
        return bytes(size)

    def read_pointer(self, address):
        return 0x400000

    def get_module_range(self, name):
        return 0x400000, 0x500000

    def find_patterns(self, patterns, start=0, end=0):
        return [0x400000 + 0x100 * i for i in range(len(patterns))]

    def alloc(self, size, near=0, prot=0):
        self._address += 0x10000 + size
        return self._address - size & ~0xffff

    def register_symbol(self, name, address):
        pass

    unregister_symbol = free = protect = patch = lambda self, *args: None


class AutoAssembler():
    """
    target: a Target
    run_lua: function that is called with Lua code and True if it must only be checked.
             It returns text for the script or None, and raises TargetError.
    """
    def __init__(self, target, run_lua=None):
        self.target = target
        self.run_lua = run_lua

    def enable(self, text):
        """
        Runs the section [ENABLE]. Returns a ScriptState, or raises TargetError. Then nothing was changed.
        """
        self.target.refresh()
        return _Run(self.target, ScriptState(), self.run_lua, False).run(_get_section(_get_lines(text), 'enable'))

    def disable(self, text, state):
        self.target.refresh()
        _Run(self.target, state, self.run_lua, False).run(_get_section(_get_lines(text), 'disable'))

    def execute(self, text):
        """
        Runs a script without sections
        """
        self.target.refresh()
        return _Run(self.target, ScriptState(), self.run_lua, False).run(_get_section(_get_lines(text), None))


def check_script(text, is_64bit=True, run_lua=None):
    """
    Raises TargetError if the script has an error that can be found without a process
    """
    lines = _get_lines(text)
    state = _Run(_CheckTarget(is_64bit), ScriptState(), run_lua, True).run(_get_section(lines, 'enable'))
    target = _CheckTarget(is_64bit)
    target.unregistered = state.local_names
    _Run(target, state, run_lua, True).run(_get_section(lines, 'disable'))
