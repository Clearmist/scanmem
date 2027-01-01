"""
    Files with cheat tables of Cheat Engine (*.ct)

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

import copy
import os
import re
import tempfile
import xml.etree.ElementTree as ElementTree

TABLE_VERSION = '45' # Cheat Engine warns about versions that are newer than itself
MAX_FILE_SIZE = 256 << 20
MAX_LENGTH = 65536 # of strings and byte arrays
MAX_DEPTH = 100
# our own elements, Cheat Engine does not know them
INFO_ELEMENT = 'GameConqueror'
NOTES_ELEMENT = 'GameConquerorNotes'
CANDIDATES_ELEMENT = 'GameConquerorCandidates'
# what JSON files have under names of our own, see Entry.get_extras()
CONTENT_ELEMENTS = ('ID', 'Description', NOTES_ELEMENT, 'Address', 'Offsets', 'AssemblerScript')
INFO_NAMES = ('executable', 'base_address', 'version', 'store', 'note', 'created', 'updated')

GROUP = 'group'
SCRIPT = 'script'
VALUE = 'value'

SCRIPT_TYPE = 'Auto Assembler Script'
# type in the file, in lower case -> our type if it is signed, and if not
TYPES = {'byte': ('int8', 'uint8'),
         '2 bytes': ('int16', 'uint16'),
         '4 bytes': ('int32', 'uint32'),
         '8 bytes': ('int64', 'uint64'),
         'pointer': ('uint64', 'uint64'),
         'float': ('float32', 'float32'),
         'double': ('float64', 'float64'),
         'string': ('string', 'string'),
         'array of byte': ('bytearray', 'bytearray')}
# our type -> (type in the file, is it signed)
FILE_TYPES = {'int8': ('Byte', True), 'uint8': ('Byte', False),
              'int16': ('2 Bytes', True), 'uint16': ('2 Bytes', False),
              'int32': ('4 Bytes', True), 'uint32': ('4 Bytes', False),
              'int64': ('8 Bytes', True), 'uint64': ('8 Bytes', False),
              'float32': ('Float', None), 'float64': ('Double', None),
              'string': ('String', None), 'bytearray': ('Array of byte', None)}


class TableError(Exception):
    """
    An error that is shown to the user
    """


class DropDownList():
    def __init__(self, element):
        def has_flag(name):
            return element.get(name) == '1'
        self.items = [] # (value, description)
        for line in (element.text or '').split('\n'):
            line = line.strip()
            if line:
                value, _colon, description = line.partition(':')
                self.items.append((value.strip(), description.strip() or value.strip()))
        self.is_read_only = has_flag('ReadOnly')            # only these values can be chosen
        self.shows_description = has_flag('DisplayValueAsItem')

    # return the description of a value, or None
    def find_description(self, value):
        for item_value, description in self.items:
            if item_value.lower() == value.lower():
                return description
        return None

    # the reverse, a value also stands for itself
    def find_value(self, text):
        for value, description in self.items:
            if text == description:
                return value
        return text


class Entry():
    """
    A row of the cheat list: a group, a script, or a value
    """
    def __init__(self, kind, description='', typestr='', address='', length=0):
        self.kind = kind
        self.description = description
        self.notes = ''
        self.typestr = typestr     # our type, or the one in the file if it is not supported
        self.is_supported = True
        self.address = address     # an expression
        self.offsets = []          # expressions, the one of the innermost pointer is the last one
        self.candidates = []       # other pointers that may lead to the value, see pointerfinder.Candidate.to_text()
        self.restarts = 0          # how many restarts of the game the candidates have passed
        self.length = length       # of strings and byte arrays
        self.script = ''
        self.color = None          # '#rrggbb'
        self.options = set()       # e.g. 'moHideChildren'
        self.drop_down = None
        self.drop_down_link = None # description of the entry that has the list
        self.is_hex = False
        self.children = []
        self.id = None
        self._element = None
        self._loaded = None
        # The rest is not saved, see cheatlist.py
        self.is_active = False     # an enabled script, or a locked value
        self.value = None          # as text, None if it could not be read
        self.current_address = None
        self.checked_instance = None # the instance of the game in which the candidates were checked last
        self.state = None          # ScriptState of an enabled script

    # what is only written if it was changed
    def _get_state(self):
        return (self.kind, self.typestr, self.length)

    @classmethod
    def from_element(cls, element, depth=0):
        if depth > MAX_DEPTH:
            raise TableError(_('This table has too many levels.'))
        def get(name, default=''):
            child = element.find(name)
            return default if child is None or child.text is None else child.text.strip()

        file_type = get('VariableType')
        if get('GroupHeader') == '1' or (not file_type and element.find('Address') is None):
            kind = GROUP
        elif file_type.lower() == SCRIPT_TYPE.lower():
            kind = SCRIPT
        else:
            kind = VALUE
        entry = cls(kind)
        entry._element = element
        entry.id = get('ID') or None
        description = get('Description')
        if len(description) > 1 and description[0] == description[-1] == '"':
            description = description[1:-1]
        entry.description = description
        entry.notes = get(NOTES_ELEMENT)
        color = get('Color')
        if re.match(r'[0-9A-Fa-f]{6}$', color) and int(color, 16) != 0: # black is the default
            entry.color = '#' + (color[4:6] + color[2:4] + color[0:2]).lower() # it is saved as BGR
        options = element.find('Options')
        if options is not None:
            entry.options = {name for name, value in options.attrib.items() if value == '1'}
            if 'moBindActivation' in entry.options: # the old name for both
                entry.options |= {'moActivateChildrenAsWell', 'moDeactivateChildrenAsWell'}

        if kind == SCRIPT:
            script = element.find('AssemblerScript')
            entry.script = script.text or '' if script is not None else ''
        elif kind == VALUE:
            entry._read_value(file_type, get, element)
        children = element.find('CheatEntries')
        if children is not None:
            entry.children = [cls.from_element(i, depth + 1) for i in children.findall('CheatEntry')]
        entry._loaded = entry._get_state()
        return entry

    def _read_value(self, file_type, get, element):
        self.is_supported = file_type.lower() in TYPES and get('Unicode') != '1'
        if self.is_supported:
            self.typestr = TYPES[file_type.lower()][0 if get('ShowAsSigned') == '1' else 1]
        else:
            self.typestr = file_type
        try:
            self.length = max(0, int(get('Length') or get('ByteLength') or 0))
        except ValueError:
            pass
        if self.typestr in ('string', 'bytearray') and not 0 < self.length <= MAX_LENGTH:
            self.length = min(self.length, MAX_LENGTH) or 1
        self.is_hex = get('ShowAsHex') == '1' or file_type.lower() == 'pointer'
        self.address = get('Address')
        offsets = element.find('Offsets')
        if offsets is not None:
            self.offsets = [(i.text or '0').strip() for i in offsets.findall('Offset')]
        candidates = element.find(CANDIDATES_ELEMENT)
        if candidates is not None:
            self.candidates = [i.strip() for i in (candidates.text or '').splitlines() if i.strip()]
            try:
                self.restarts = max(0, int(candidates.get('restarts') or 0))
            except ValueError:
                pass
        drop_down = element.find('DropDownList')
        if drop_down is not None:
            self.drop_down = DropDownList(drop_down)
        self.drop_down_link = get('DropDownListLink') or None

    def to_element(self):
        element = self._make_element()
        if self.children:
            children = ElementTree.SubElement(element, 'CheatEntries')
            children.extend(i.to_element() for i in self.children)
        return element

    # Return the element without the children
    def _make_element(self):
        element = ElementTree.Element('CheatEntry')
        if self._element is not None:
            element.extend(copy.deepcopy([i for i in self._element if i.tag != 'CheatEntries']))
        def put(name, text):
            child = element.find(name)
            if text is None:
                if child is not None:
                    element.remove(child)
                return
            if child is None:
                child = ElementTree.SubElement(element, name)
            child.text = text

        put('ID', None if self.id is None else str(self.id))
        put('Description', '"%s"' % (clean_text(self.description),))
        put(NOTES_ELEMENT, clean_text(self.notes) or None)
        if self._element is None or self._loaded != self._get_state():
            put('GroupHeader', '1' if self.kind == GROUP else None)
            if self.kind == SCRIPT:
                put('VariableType', SCRIPT_TYPE)
            elif self.kind == VALUE and self.is_supported:
                file_type, is_signed = FILE_TYPES[self.typestr]
                put('ShowAsSigned', None if is_signed is None else str(int(is_signed)))
                put('VariableType', file_type)
                put('Length', str(self.length) if self.typestr == 'string' else None)
                put('ByteLength', str(self.length) if self.typestr == 'bytearray' else None)
                if self.typestr == 'string':
                    put('Unicode', '0')
                    put('ZeroTerminate', '0')
        if self.kind == SCRIPT:
            put('AssemblerScript', self.script)
        elif self.kind == VALUE:
            put('Address', self.address)
            old = element.find('Offsets')
            if [(i.text or '0').strip() for i in (old.findall('Offset') if old is not None else [])] != self.offsets:
                if old is not None:
                    element.remove(old)
                if self.offsets:
                    offsets = ElementTree.SubElement(element, 'Offsets')
                    for text in self.offsets:
                        ElementTree.SubElement(offsets, 'Offset').text = text
            put(CANDIDATES_ELEMENT, clean_text('\n'.join(self.candidates)) or None)
            if self.candidates:
                element.find(CANDIDATES_ELEMENT).set('restarts', str(self.restarts))
        return element

    def get_extras(self):
        """
        Returns what a cheat table has about this entry, but not its public attributes that a JSON
        file saves by itself. This is a list for add_extras().
        """
        plain = Entry(self.kind, self.description, self.typestr, self.address, self.length)
        plain.id, plain.notes, plain.script, plain.offsets = self.id, self.notes, self.script, self.offsets
        plain.candidates, plain.restarts = self.candidates, self.restarts
        plain.is_supported = self.is_supported
        known = plain._make_element()
        extras = []
        for child in self._make_element():
            if child.tag == 'LastState': # an old value
                continue
            extra = element_to_object(child)
            other = known.find(child.tag)
            if other is not None and child.tag in CONTENT_ELEMENTS:
                if not any(i.attrib for i in child.iter()):
                    continue
                child = copy.deepcopy(child) # only the attributes are not known
                for i in child.iter():
                    i.text = None
                extra = element_to_object(child)
            elif other is not None and element_to_object(other) == extra:
                continue
            extras.append(extra)
        return sorted(extras, key=lambda extra: extra['name']) # the order has no meaning

    def add_extras(self, extras):
        """
        Returns an entry that also has the result of get_extras(). Raises ValueError.
        """
        element = self._make_element()
        for extra in objects_to_elements(extras):
            old = element.find(extra.tag)
            if old is not None and extra.tag in CONTENT_ELEMENTS:
                for i, other in zip(old.iter(), extra.iter()):
                    i.attrib.update(other.attrib)
                continue
            if old is not None:
                element.remove(old)
            element.append(extra)
        entry = Entry.from_element(element)
        entry.value, entry.current_address = self.value, self.current_address
        entry.children = self.children
        return entry

    def walk(self):
        """
        Yields this entry and all below it
        """
        yield self
        for child in self.children:
            yield from child.walk()


def clean_text(text):
    """
    Returns the text without the control characters that XML does not allow
    """
    return re.sub('[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]', '', text)


def element_to_object(element):
    """
    Returns an XML element as an object for a JSON file
    """
    children = [element_to_object(i) for i in element]
    text = element.text or ''
    return {'name': element.tag,
            **({'attributes': dict(element.attrib)} if element.attrib else {}),
            **({'text': text} if text.strip() else {}),
            **({'children': children} if children else {})}


def objects_to_elements(objects, depth=0):
    """
    The reverse for a list of objects. Raises ValueError if they are not valid.
    """
    def check(is_valid):
        if not is_valid:
            raise ValueError
    def is_name(name):
        return isinstance(name, str) and re.fullmatch(r'[A-Za-z_][\w.-]*', name) is not None
    check(isinstance(objects, list) and depth <= MAX_DEPTH)
    elements = []
    for data in objects:
        check(isinstance(data, dict) and is_name(data.get('name')))
        attributes, text = data.get('attributes', {}), data.get('text', '')
        check(isinstance(attributes, dict) and isinstance(text, str))
        check(all(is_name(name) and isinstance(value, str) for name, value in attributes.items()))
        element = ElementTree.Element(data['name'], {name: clean_text(i) for name, i in attributes.items()})
        element.text = clean_text(text) or None
        element.extend(objects_to_elements(data.get('children', []), depth + 1))
        elements.append(element)
    return elements


def read_root(path):
    """
    Returns the root element of a table. Raises TableError or OSError.
    """
    if os.path.getsize(path) > MAX_FILE_SIZE:
        raise TableError(_('This file is too large.'))
    with open(path, 'rb') as f:
        return parse_root(f.read())


def parse_root(data):
    """
    Returns the root element for the contents of a file. Raises TableError.
    """
    # tables do not need this, and it could make a small file huge
    if re.search(rb'<!(DOCTYPE|ENTITY)', data):
        raise TableError(_('This is not a cheat table.'))
    try:
        root = ElementTree.fromstring(data)
    except (ElementTree.ParseError, ValueError, LookupError) as e:
        raise TableError(_('This file is damaged or is not a cheat table: %s') % (e,)) from None
    if root.tag != 'CheatTable':
        raise TableError(_('This is not a cheat table.'))
    return root


def root_to_bytes(root):
    return ElementTree.tostring(root, encoding='utf-8', xml_declaration=True) + b'\n'


def get_info(root):
    """
    Returns what Game Conqueror saved about the file, as a dict of texts with some of INFO_NAMES
    """
    element = root.find(INFO_ELEMENT)
    if element is None:
        return {}
    texts = {name: (element.findtext(name) or '').strip() for name in INFO_NAMES}
    return {name: text for name, text in texts.items() if text}


def set_info(root, info):
    """
    The reverse
    """
    old = root.find(INFO_ELEMENT)
    if old is not None:
        root.remove(old)
    if any(info.values()):
        element = ElementTree.SubElement(root, INFO_ELEMENT)
        for name in INFO_NAMES:
            if info.get(name):
                ElementTree.SubElement(element, name).text = clean_text(info[name])


def remove_candidates(root):
    """
    Removes the other possible pointers of all entries. Returns False if there are none.
    """
    parents = [i for i in root.iter('CheatEntry') if i.find(CANDIDATES_ELEMENT) is not None]
    for parent in parents:
        for element in parent.findall(CANDIDATES_ELEMENT):
            parent.remove(element)
    return bool(parents)


def set_lua(root, lua):
    """
    Replaces the Lua code of a table
    """
    element = root.find('LuaScript')
    if not lua.strip():
        if element is not None:
            root.remove(element)
        return
    if element is None:
        element = ElementTree.SubElement(root, 'LuaScript')
    element.text = clean_text(lua)


class CheatTable():
    """
    The contents of a file. What Game Conqueror does not know is kept for saving.
    """
    def __init__(self):
        self.entries = []
        self.lua = ''
        self.symbols = [] # (name, address expression)
        self.info = {}    # see get_info()
        self._root = None

    def is_new(self):
        """
        Returns False if there are contents of a file that have to be kept
        """
        return self._root is None

    def get_extras(self):
        """
        Returns the contents of a cheat table that Game Conqueror does not know, as a list for set_extras()
        """
        return [element_to_object(element) for element in self._get_unknown()
                if element.tag != 'UserdefinedSymbols']

    def set_extras(self, extras):
        """
        Has to be called before this table is used. Raises ValueError.
        """
        elements = objects_to_elements(extras)
        if elements:
            self._root = ElementTree.Element('CheatTable', {'CheatEngineTableVersion': TABLE_VERSION})
            self._root.extend(elements)

    # the signature is for the old contents
    def _get_unknown(self):
        return [element for element in (self._root if self._root is not None else [])
                if element.tag not in ('CheatEntries', 'LuaScript', 'Signature', INFO_ELEMENT)]

    # Add the symbols that are not in the element yet, e.g. those from another file
    def _add_symbols(self, root):
        parent = root.find('UserdefinedSymbols')
        known = set()
        if parent is not None:
            known = {(i.findtext('Name', '').strip(), i.findtext('Address', '').strip()) for i in parent}
        for symbol in self.symbols:
            if symbol not in known:
                known.add(symbol)
                if parent is None:
                    parent = ElementTree.SubElement(root, 'UserdefinedSymbols')
                element = ElementTree.SubElement(parent, 'SymbolEntry')
                for name, text in zip(('Name', 'Address'), symbol):
                    ElementTree.SubElement(element, name).text = text

    @classmethod
    def load(cls, path):
        """
        Raises TableError or OSError
        """
        root = read_root(path)
        table = cls()
        table._root = root
        table.info = get_info(root)
        entries = root.find('CheatEntries')
        if entries is not None:
            table.entries = [Entry.from_element(i) for i in entries.findall('CheatEntry')]
        lua = root.find('LuaScript')
        table.lua = (lua.text or '') if lua is not None else ''
        for symbol in root.iterfind('UserdefinedSymbols/SymbolEntry'):
            name, address = symbol.findtext('Name', ''), symbol.findtext('Address', '')
            if name.strip() and address.strip():
                table.symbols.append((name.strip(), address.strip()))
        return table

    def to_bytes(self):
        """
        Returns the contents of the file
        """
        used = set()
        entries = [i for entry in self.entries for i in entry.walk()]
        for entry in entries: # copies of an entry have the same number
            if entry.id in used:
                entry.id = None
            used.add(entry.id)
        numbers = [int(i) for i in used if i is not None and i.isdigit()]
        next_id = max(numbers, default=-1) + 1
        for entry in entries:
            if entry.id is None:
                entry.id = str(next_id)
                next_id += 1

        root = ElementTree.Element('CheatTable', {'CheatEngineTableVersion': TABLE_VERSION}
                                                 if self._root is None else dict(self._root.attrib))
        children = ElementTree.SubElement(root, 'CheatEntries')
        children.extend(entry.to_element() for entry in self.entries)
        root.extend(copy.deepcopy(self._get_unknown()))
        self._add_symbols(root)
        if self.lua.strip():
            ElementTree.SubElement(root, 'LuaScript').text = self.lua
        set_info(root, self.info)
        ElementTree.indent(root)
        return root_to_bytes(root)

    def save(self, path):
        """
        Raises OSError. The old file is only replaced if everything worked.
        """
        write_file(path, self.to_bytes())


def write_file(path, data, owner=None):
    """
    Replaces a file at once, and keeps its owner and permissions. Raises OSError.

    owner: (user id, group id) that the file gets instead if this is run by root
    """
    path = os.path.realpath(path)
    directory = os.path.dirname(path)
    fd, temporary = tempfile.mkstemp(prefix='.' + os.path.basename(path), dir=directory)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        try:
            old = os.stat(path)
            os.chmod(temporary, old.st_mode & 0o777)
        except FileNotFoundError:
            old = os.stat(directory) # as root, new files belong to the user of the directory
            umask = os.umask(0)
            os.umask(umask)
            os.chmod(temporary, 0o666 & ~umask)
        if os.geteuid() == 0:
            os.chown(temporary, *(owner or (old.st_uid, old.st_gid)))
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise
