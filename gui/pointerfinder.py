"""
    Find addresses that are still valid after a program was started again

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

import logging
import re
import time

from target import Target, TargetError, format_pointer, is_module_address

log = logging.getLogger(__name__) # only shown by scripts/dev.sh

MAX_LOGGED_MATCHES = 500
MAX_RESULTS = 200000          # the right one is among them more often if there are many
MAX_LOGGED = 20000
LEVEL_COST = 0x80             # one more pointer is as bad as adding this to an offset
MAX_SAVED = 1000              # candidates that are saved with an entry
MIN_RESTARTS = 2              # before several candidates can be accepted
# How many pointers can follow each other, and the largest offset. An item of a list in a game with
# Unity needs about 7: the class, its static fields, two objects, the list, its array, and the item.
QUICK_LIMITS = (8, 0x1000)
THOROUGH_LIMITS = (10, 0x1000)

# the numbers of pointers_result_t in pointers.h
OK, NO_ACCESS, NO_MEMORY, STOPPED = range(4)
MESSAGES = {NO_ACCESS: lambda: _('The memory of the game cannot be read. Maybe the game has exited.'),
            NO_MEMORY: lambda: _('There is not enough memory for this search.')}

REGEX_SYSTEM_PATH = re.compile(r'(/usr)?/lib(32|64|exec)?/|.*/windows/(system32|syswow64|winsxs)/|.*/lib(32|64)?/wine/|'
                               r'.*/steam-runtime|.*/SteamLinuxRuntime', re.IGNORECASE)
REGEX_GROUPED_NUMBER = re.compile(r"[+-]?\d{1,3}(?:([,.' \u00a0\u2009\u202f\u2019])\d{3})(?:\1\d{3})*")


REGEX_SAVED = re.compile(r'(.+?)((?:, [0-9A-F]{1,16})+)', re.IGNORECASE)


class Candidate():
    """
    A possible permanent address

    base: expression of the first pointer, e.g. 'game.exe+1A2B'
    steps: the numbers that are added after each pointer, in the order in which they are used
    """
    def __init__(self, base, steps, is_system=False):
        self.base = base
        self.steps = tuple(steps)
        self.is_system = is_system

    # as the cheat list has them: the last one is used first
    def get_offsets(self):
        return ['%X' % (step,) for step in reversed(self.steps)]

    def format(self):
        return format_pointer(self.base, self.get_offsets())

    def to_text(self):
        """
        Returns the text that is saved with an entry, e.g. 'game.exe+1A2B, B8, 0, 28'
        """
        return ', '.join([self.base] + self.get_offsets()[::-1])

    @classmethod
    def from_text(cls, text):
        """
        The reverse, returns None if the text is not valid
        """
        match = REGEX_SAVED.fullmatch(text.strip())
        if match is None or not is_module_address(match.group(1)):
            return None
        return cls(match.group(1), [int(i, 16) for i in match.group(2).split(',')[1:]])

    # The best candidate has the smallest key. Large steps are a sign of a pointer that leads to another
    # object by chance, so a long route with small steps can be better than a short one.
    def get_rank(self):
        return self.is_system, sum(self.steps) + LEVEL_COST * len(self.steps), self.base, self.steps


class Selection():
    """
    The candidates that are left, and how often the game was restarted to check them

    candidates: the best one is the first one
    restarts: how many restarts they have passed
    instance: the instance of the game that they were found or checked in, None if it is not known
    """
    def __init__(self, candidates, restarts=0, instance=None):
        self.candidates = candidates
        self.restarts = restarts
        self.instance = instance
        self._old_count = len(candidates)

    def start_round(self):
        """
        The game was restarted, so the next matches are compared with the current candidates
        """
        self._old_count = len(self.candidates)

    def finish_round(self, matches, instance):
        """
        Keeps the candidates that lead to the right address in this instance of the game. Returns
        True if another restart is not expected to help.
        """
        is_restart = self.instance is not None and instance != self.instance
        self.restarts += is_restart
        self.instance = instance
        self.candidates = matches
        if len(matches) == 1:
            return self.restarts > 0
        # Several of them can be permanent, e.g. if the game has two pointers to the same object.
        # Then no restart would ever remove the others.
        return is_restart and self.restarts >= MIN_RESTARTS and len(matches) == self._old_count


class Resolver():
    """
    Finds out where many candidates lead to. They have a lot of pointers in common, and each one
    is only read once.
    """
    def __init__(self, target):
        self._target = target
        self._bases = {}
        self._pointers = {}

    def _read_pointer(self, address):
        if address not in self._pointers:
            try:
                self._pointers[address] = self._target.read_pointer(address)
            except TargetError:
                self._pointers[address] = None
        return self._pointers[address]

    # return None if it does not lead anywhere
    def get_address(self, candidate):
        if candidate.base not in self._bases:
            try:
                self._bases[candidate.base] = self._target.evaluate(candidate.base)
            except TargetError:
                self._bases[candidate.base] = None
        address = self._bases[candidate.base]
        for step in candidate.steps:
            if address is None:
                return None
            address = self._read_pointer(address)
            if not address:
                return None
            address += step
        return address

    # return the address of the pointer that is used last
    def get_last_pointer(self, candidate):
        return self.get_address(Candidate(candidate.base, candidate.steps[:-1]))


def is_system_path(path):
    return REGEX_SYSTEM_PATH.match(path) is not None


def get_ranges(target):
    """
    Returns a list of (start, end) of the memory that can have pointers
    """
    ranges = []
    for region in target.maps:
        # reading devices can have side effects
        if region['flags'][:2] != 'rw' or region['pathname'].startswith(('/dev/', '[v', 'anon_inode:')):
            continue
        if ranges and ranges[-1][1] == region['start_addr']:
            ranges[-1] = ranges[-1][0], region['end_addr']
        else:
            ranges.append((region['start_addr'], region['end_addr']))
    return ranges


def get_static_ranges(target, with_system):
    """
    Returns a list of (start, end) of the programs and libraries
    """
    ranges = []
    for module in target.modules.get_all():
        if not target.modules.has_code(module) or (not with_system and is_system_path(module.path)):
            continue
        start, end = module.start, target.modules.get_end(module)
        if ranges and start < ranges[-1][1]: # they must not overlap
            start = ranges[-1][1]
        if start < end:
            ranges.append((start, end))
    return ranges


class Search():
    """
    Searches for permanent addresses that lead to an address. run() can be called by a worker thread.

    backend: instance of Scanmem
    is_thorough: run() also sets this if it searched thoroughly by itself
    """
    def __init__(self, backend, pid, address, is_thorough=False):
        self._backend = backend
        self._target = Target(pid) # not shared with the main thread
        self._address = address
        self.is_thorough = is_thorough
        self._status = backend.new_pointer_status()

    def get_progress(self):
        return self._status.progress

    def stop(self):
        self._status.stop = 1

    def run(self):
        """
        Returns (result, candidates), the best candidate is the first one
        """
        try:
            # Few games keep their data in libraries of the system. Only look there if nothing
            # else was found, since these libraries also lead to many addresses by chance.
            result, candidates = self._run(False)
            if result == OK and not candidates:
                result, candidates = self._run(True)
            if result == OK and not self.is_thorough and self._has_single_last_pointer(candidates):
                result, candidates = self._widen(candidates)
            return result, candidates
        finally:
            self._target.close()

    # If all candidates use the same pointer at the end, they are all wrong if that one is not
    # permanent. The check after the restart would come too late to find others.
    def _has_single_last_pointer(self, candidates):
        resolver = Resolver(self._target)
        return len({resolver.get_last_pointer(candidate) for candidate in candidates}) == 1

    # Search thoroughly and add what was found to the candidates
    def _widen(self, candidates):
        log.debug('all candidates use the same last pointer, so search thoroughly')
        self.is_thorough = True
        result, more = self._run(False)
        if result == NO_MEMORY: # the first candidates can still be right
            self.is_thorough = False
            return OK, candidates
        if result != OK:
            return result, []
        merged = {(i.base, i.steps): i for i in candidates + more}
        return OK, sorted(merged.values(), key=Candidate.get_rank)

    def _run(self, with_system):
        static_ranges = get_static_ranges(self._target, with_system)
        if not static_ranges:
            return OK, []
        max_level, max_offset = THOROUGH_LIMITS if self.is_thorough else QUICK_LIMITS
        ranges = get_ranges(self._target)
        log.debug('search for %X with %d levels and offsets up to %X in %d MiB, %d-byte pointers', self._address,
                  max_level, max_offset, sum(end - start for start, end in ranges) >> 20, self._target.pointer_size)
        for start, end in static_ranges:
            log.debug('static memory %X-%X %s', start, end, self._target.modules.format(start))
        start_time = time.monotonic()
        result, routes = self._backend.find_pointers(
            self._target.pid, self._address, self._target.pointer_size, ranges,
            static_ranges, max_level, max_offset, MAX_RESULTS, self._status)
        log.debug('result %d with %d routes after %.1f s', result, len(routes), time.monotonic() - start_time)
        if result != OK:
            return result, []
        if len(routes) == MAX_RESULTS:
            log.debug('there are more routes than the limit, so the right one may be missing')
        candidates = self._get_candidates(routes)
        log.debug('%d candidates still lead to the address', len(candidates))
        if log.isEnabledFor(logging.DEBUG):
            log.debug('candidates:\n%s', '\n'.join(i.format() for i in candidates[:MAX_LOGGED]))
        return OK, candidates

    def _get_candidates(self, routes):
        bases = {}
        candidates = []
        resolver = Resolver(self._target)
        for start, steps in routes:
            if self._status.stop:
                break
            if start not in bases:
                module = self._target.modules.find(start)
                bases[start] = self._target.get_module_address(start), module and is_system_path(module.path)
            base, is_system = bases[start]
            if base is None:
                continue
            candidate = Candidate(base, steps, bool(is_system))
            # the game was running during the search
            if resolver.get_address(candidate) == self._address:
                candidates.append(candidate)
        return sorted(candidates, key=Candidate.get_rank)


def is_same_value(typestr, text, value):
    """
    Is the value in memory the one that the game shows? Games round or cut off numbers, and
    group their digits.

    text: what the user entered
    value: text of the value in memory, or None
    """
    if value is None:
        return False
    if typestr == 'string':
        return bool(text) and value.startswith(text)
    text = text.strip()
    if typestr == 'bytearray':
        return text.lower().split() == value.lower().split()
    try:
        if 'int' in typestr:
            return parse_integer(text) == int(value)
        numbers = [text.replace(',', '.')]
        if REGEX_GROUPED_NUMBER.fullmatch(text):
            numbers.append(re.sub(r'[^\d+-]', '', text)) # it can be both
        for number in numbers:
            digits = len(number.partition('.')[2])
            if abs(float(number) - float(value)) < 10 ** -digits:
                return True
    except ValueError:
        pass
    return False


# raise ValueError if it is not a number
def parse_integer(text):
    text = text.strip()
    if REGEX_GROUPED_NUMBER.fullmatch(text):
        text = re.sub(r'[^\d+-]', '', text)
    return int(text)


def is_valid_input(typestr, text):
    """
    Can this be a value of the type?
    """
    try:
        if 'int' in typestr:
            parse_integer(text)
        elif 'float' in typestr:
            float(re.sub(r"[ ']", '', text).replace(',', '.'))
        elif typestr == 'bytearray':
            bytes.fromhex(text)
    except ValueError:
        return False
    return bool(text.strip())


def check_candidates(target, candidates, is_match):
    """
    Returns (matches, addresses): the candidates that lead to the right value now, in the same
    order, and the number of different addresses that they lead to

    is_match: function that is called with an address and returns True if its value is right
    """
    resolver = Resolver(target)
    results = {None: False}
    matches = []
    addresses = set()
    for candidate in candidates:
        address = resolver.get_address(candidate)
        if address not in results:
            results[address] = is_match(address)
        if results[address]:
            matches.append(candidate)
            addresses.add(address)
    log.debug('%d of %d candidates match, at %d addresses. All lead to %d addresses.', len(matches),
              len(candidates), len(addresses), len(results) - 1)
    if matches and log.isEnabledFor(logging.DEBUG):
        log.debug('matches:\n%s', '\n'.join(i.format() for i in matches[:MAX_LOGGED_MATCHES]))
    return matches, len(addresses)
