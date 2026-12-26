#!/usr/bin/env python3
"""
    Compare the assembler of Game Conqueror with the one of GNU binutils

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

import builtins
import os
import re
import shutil
import subprocess
import sys
import tempfile

builtins._ = lambda text: text
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'gui'))
import x86asm

SLOT_SIZE = 32
SLOTS_PER_JOB = 4000
SIZE_NAMES = {1: 'byte ptr', 2: 'word ptr', 4: 'dword ptr', 6: 'fword ptr', 8: 'qword ptr', 10: 'tbyte ptr',
              16: 'xmmword ptr', 32: 'ymmword ptr'}
# operands of memory: (Cheat Engine, GNU)
MEMORY_64 = [('[rax]', '[rax]'), ('[r13]', '[r13]'), ('[rsp+8]', '[rsp+8]'), ('[r12-80]', '[r12-0x80]'),
             ('[rbp+r9*4+1234]', '[rbp+r9*4+0x1234]'), ('[rcx*8+10]', '[rcx*8+0x10]'), ('[symbol]', '[rip+symbol]'),
             ('[symbol+4]', '[rip+symbol+4]'), ('[r8+r10]', '[r8+r10]'), ('[eax+4]', '[eax+4]')]
MEMORY_32 = [('[eax]', '[eax]'), ('[ebp]', '[ebp]'), ('[esp+8]', '[esp+8]'), ('[ebx+ecx*4-81]', '[ebx+ecx*4-0x81]'),
             ('[ecx*8+10]', '[ecx*8+0x10]'), ('[12345678]', 'ds:[0x12345678]')]
REGISTER_SETS = {1: ['al', 'dl', 'r9b', 'sil'], 2: ['ax', 'dx', 'r9w'], 4: ['eax', 'edx', 'r9d'], 8: ['rax', 'rdx', 'r9']}
# these have another name or no size in GNU as
GNU_NAMES = {'retn': 'ret', 'pushad': 'pusha', 'popad': 'popa', 'pushfd': 'pushf', 'popfd': 'popf', 'wait': 'fwait'}


def get_samples(wanted, bits):
    """Returns a list of (Cheat Engine, GNU) for an operand of the table"""
    def registers(size):
        return [(i, i) for i in REGISTER_SETS[size]
                if bits == 64 or not re.search(r'r\d|^r|sil', i)]
    def vectors(prefix):
        return [(prefix + i, prefix + i) for i in (('0', '5', '12') if bits == 64 and prefix != 'mm' else ('0', '5'))]
    def memory(size):
        name = SIZE_NAMES[size] + ' ' if size else ''
        return [(name + a, name + b) for a, b in (MEMORY_64 if bits == 64 else MEMORY_32)]

    immediates = {'ib': ['7f', 'ff'], 'ibs': ['7f', '-80'], 'iw': ['1234'], 'id': ['12345678', '-81'],
                  'ids': ['12345678', '-81'], 'iq': ['123456789abcdef0']}
    if wanted in immediates:
        return [(i, i.replace('-', '-0x') if '-' in i else '0x' + i) for i in immediates[wanted]]
    if wanted in ('cb', 'cd'):
        return [('here', 'here'), ('symbol', 'symbol')] if wanted == 'cd' else [('here', 'here')]
    if wanted == 'sti':
        return [('st(3)', 'st(3)'), ('st(0)', 'st(0)')]
    if wanted == 'st0':
        return [('st(0)', 'st')]
    if wanted == 'sreg':
        return [('ds', 'ds'), ('gs', 'gs')]
    if wanted in ('1', 'cl') or wanted in x86asm.REGISTERS:
        return [(wanted, wanted)]
    if wanted[0] == 'o':
        if bits == 32:
            return [('[12345678]', 'ds:[0x12345678]')]
        return [('[1122334455667788]', '[0x1122334455667788]')]
    match = re.match(r'(v?)([xy]?mm|r|b)(\d*)(m?)$', wanted)
    if match and wanted not in ('mm32', 'mm64'):
        if match.group(2) in ('r', 'b'):
            return registers(int(match.group(3)) // 8)
        return vectors(match.group(2))
    if wanted in ('xrm', 'yrm', 'mrm'):
        return vectors({'x': 'xmm', 'y': 'ymm', 'm': 'mm'}[wanted[0]])
    match = re.match(r'(rm|xm|ym|mm|m)(\d*)$', wanted)
    size = int(match.group(2)) // 8 if match.group(2) else None
    samples = memory(size)
    if match.group(1) == 'rm':
        samples = registers(size) + samples
    elif match.group(1) != 'm':
        samples = vectors({'x': 'xmm', 'y': 'ymm', 'm': 'mm'}[match.group(1)[0]]) + samples
    return samples


def make_cases(bits):
    cases = []
    for name, forms in x86asm._make_forms().items():
        for form in forms:
            if form.only not in (None, bits) or (bits == 32 and (form.rex_w or 'rm64' in form.operands)):
                continue
            samples = [get_samples(i, bits) for i in form.operands]
            if any(not i for i in samples):
                continue
            # vary one operand at a time, and all together
            choices = {tuple(0 for i in samples), tuple(len(i) - 1 for i in samples)}
            for position, values in enumerate(samples):
                for index in range(len(values)):
                    for others in (0, 1):
                        choices.add(tuple(index if i == position else min(others, len(v) - 1)
                                          for i, v in enumerate(samples)))
            for choice in sorted(choices):
                operands = [values[i] for values, i in zip(samples, choice)]
                cases.append((name + ' ' + ', '.join(i[0] for i in operands),
                              GNU_NAMES.get(name, name) + ' ' + ', '.join(i[1] for i in operands)))
    return list(dict.fromkeys(cases))


def disassemble(directory, name, code, bits):
    path = os.path.join(directory, name)
    with open(path, 'wb') as f:
        f.write(code)
    text = subprocess.run(['objdump', '-D', '-b', 'binary', '-m', 'i386', '-M', 'intel' + (',x86-64' if bits == 64 else ''),
                           '-w', '--no-show-raw-insn', path], check=True, stdout=subprocess.PIPE, text=True).stdout
    slots = {}
    for line in text.split('\n'):
        match = re.match(r'\s*([0-9a-f]+):\s+(.*)', line)
        if match:
            address = int(match.group(1), 16)
            slots.setdefault(address // SLOT_SIZE, []).append(match.group(2))
    for texts in slots.values():
        while texts and texts[-1] == 'int3':
            texts.pop()
    return slots


def run(bits):
    cases = make_cases(bits)
    errors = []
    checked = 0
    with tempfile.TemporaryDirectory() as directory:
        source = os.path.join(directory, 'code.s')
        gnu_object = os.path.join(directory, 'code.o')
        gnu_binary = os.path.join(directory, 'code.bin')
        while True:
            end = len(cases) * SLOT_SIZE
            with open(source, 'w') as f:
                f.write('.intel_syntax noprefix\n.text\n')
                for i, (_ce, gnu) in enumerate(cases):
                    f.write('here%d: %s\n.balign %d, 0xcc\n' % (i, re.sub(r'\bhere\b', 'here%d' % (i,), gnu), SLOT_SIZE))
                f.write('symbol: .fill 16\n')
            result = subprocess.run(['as', '--%d' % (bits,), '-o', gnu_object, source], stderr=subprocess.PIPE, text=True)
            # lines that GNU as does not accept need a closer look
            bad = {int(i) for i in re.findall(r'code\.s:(\d+): Error', result.stderr)}
            if not bad:
                break
            for line in sorted(bad):
                message = re.search(r'code\.s:%d: Error: (.*)' % (line,), result.stderr).group(1)
                errors.append('GNU as refuses: %s (%s)' % (cases[(line - 3) // 2][1], message))
            cases = [case for i, case in enumerate(cases) if 2 * i + 3 not in bad]
        subprocess.run(['objcopy', '-O', 'binary', '-j', '.text', gnu_object, gnu_binary], check=True)
        with open(gnu_binary, 'rb') as f:
            gnu_code = f.read()[:end]

        own_code = b''
        for i, (ce, _gnu) in enumerate(cases):
            address = i * SLOT_SIZE
            names = {'here': address, 'symbol': end}
            try:
                code = x86asm.Assembler(bits == 64, names.__getitem__).assemble(ce, address)
            except x86asm.TargetError as e:
                errors.append('%s: %s' % (ce, e))
                code = b''
            own_code += code + b'\xcc' * (SLOT_SIZE - len(code))
        own = disassemble(directory, 'own', own_code, bits)
        gnu = disassemble(directory, 'gnu', gnu_code, bits)
        for i, (ce, gnu_text) in enumerate(cases):
            a, b = (gnu_code[i * SLOT_SIZE:(i + 1) * SLOT_SIZE], own_code[i * SLOT_SIZE:(i + 1) * SLOT_SIZE])
            checked += 1
            # another encoding of the same instruction is fine
            if a != b and own[i] != gnu[i] and ce != 'xchg rax, rax':
                errors.append('%s: %s (%s), but GNU as has %s (%s)' % (
                    ce, b.rstrip(b'\xcc').hex(), own[i], a.rstrip(b'\xcc').hex(), gnu[i]))
    return checked, errors


# how Cheat Engine understands what is not clear
CONVENTIONS = [
    ('movsx r10,[symbol+02]', '4c0fbe15 fa0f0000'),
    ('mov [rsi],6', 'c706 06000000'),
    ('cmp [symbol],1', '833d f90f0000 01'),
    ('mov eax,FFFFFFFF', 'b8 ffffffff'),
    ('add eax,FFFFFFFF', '83c0 ff'),
    ('mov [rax],(float)1.5', 'c700 0000c03f'),
    ('mov eax,(int)12', 'b8 0c000000'),
    ('mov eax,12', 'b8 12000000'),
    ('mov eax,#12', 'b8 0c000000'),
    ('mov rax,gs:[30]', '65488b0425 30000000'),
    ('mov rcx,symbol[rax]', None),
    ('jmp far symbol', 'ff2500000000 0010004001000000'),
    ('jmp short symbol', None),
    ('mov rax,ah', None),
    ('mov r9b,ah', None),
    ('foo eax', None),
    ('mov eax,[rax+rbx+rcx]', None),
    ('mov eax,[eax+rbx]', None),
    ('mov eax', None),
    ('mov eax,', None),
    ('mov eax,[', None),
    ('cmpltss xmm1,xmm2', 'f30fc2ca 01'),
    ('rep movsb', 'f3a4'),
    ('lock xadd [rcx],eax', 'f00fc101'),
    ('MOV EAX , DWORD PTR [ RCX + 10 ]', '8b41 10'),
    ('xchg eax,eax', '87c0'),
]

def check_conventions():
    errors = []
    assembler = x86asm.Assembler(True, {'symbol': 0x140001000}.__getitem__)
    for text, expected in CONVENTIONS:
        try:
            code = assembler.assemble(text, 0x140000000).hex()
        except x86asm.TargetError:
            code = None
        if code != (expected and expected.replace(' ', '')):
            errors.append('%s: %s instead of %s' % (text, code, expected))
    return errors


if __name__ == '__main__':
    errors = check_conventions()
    if all(shutil.which(i) for i in ('as', 'objdump', 'objcopy')) and os.uname().machine in ('x86_64', 'i686'):
        for bits in (64, 32):
            checked, new_errors = run(bits)
            print('%d bits: %d instructions checked' % (bits, checked))
            errors += new_errors
    print('\n'.join(errors))
    print('%d errors' % (len(errors),))
    sys.exit(1 if errors else 0)
