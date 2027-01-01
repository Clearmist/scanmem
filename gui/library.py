"""
    The files of the cheat library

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

import codecs
import datetime
import json
import os
import re

import cheattable
import misc
from cheattable import TableError, write_file

EXTENSIONS = ('.json', '.ct')
DEFAULT_NAME = 'cheats'
# of the JSON files: 1 has arrays in 'cheat_list' and no metadata, 2 has only values, and 3 can have
# everything that is in a cheat table
LIST_VERSION = 3
SIMPLE_LIST_VERSION = 2 # still written if that is enough
# saved in JSON files without a version, not translated because clean_version() looks for it
DEFAULT_GAME_VERSION = '<place the game version here before distributing>'
# where a build of a game comes from: what is saved -> name. The builds of a game often have other addresses.
STORES = {
    'amazon': 'Amazon Games',
    'battlenet': 'Battle.net',
    'ea': 'EA app',
    'epic': 'Epic Games',
    'gog': 'GOG',
    'itch': 'itch.io',
    'microsoft': 'Microsoft Store',
    'steam': 'Steam',
    'ubisoft': 'Ubisoft Connect',
}
OTHER_STORE = 'other' # its name is translated


def is_table_file(path):
    """
    Is this XML, and not JSON? Raises OSError.
    """
    with open(path, 'rb') as f:
        return f.read(200).lstrip(b'\xef\xbb\xbf\xff\xfe\0 \t\r\n').startswith(b'<')


def read_json(path):
    """
    Returns the object in a JSON file. Raises TableError or OSError.
    """
    if os.path.getsize(path) > cheattable.MAX_FILE_SIZE:
        raise TableError(_('This file is too large.'))
    try:
        with open(path, encoding='utf-8-sig') as f:
            data = json.load(f)
    except (ValueError, RecursionError):
        raise TableError(_('This is not a cheat list.')) from None
    if not isinstance(data, dict) or not isinstance(data.get('cheats', data.get('cheat_list')), list):
        raise TableError(_('This is not a cheat list.'))
    return data


def get_object(data, name):
    """
    Returns a property that has to be an object, or an empty dict
    """
    value = data.get(name)
    return value if isinstance(value, dict) else {}


def get_text(data, name):
    value = data.get(name)
    return '' if value is None else str(value).strip()


def clean_version(version):
    """
    Returns the version of the game, '' if the user did not enter one
    """
    version = version.strip()
    return '' if version == DEFAULT_GAME_VERSION else version


def clean_store(store):
    """
    Returns a store as it is saved. One that is not known, e.g. from a newer version, is not changed.
    """
    store = store.strip()
    return store.lower() if store.lower() in (*STORES, OTHER_STORE) else store


def get_store_name(store):
    """
    Returns the text to show for a store, '' if there is none
    """
    return _('Other') if store == OTHER_STORE else STORES.get(store, store)


def get_time():
    """
    Returns the current time as it is saved
    """
    return format_time(datetime.datetime.now(datetime.timezone.utc))


def format_time(time):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ')


def parse_time(text):
    """
    Returns the time that is saved in a file, or None
    """
    try:
        time = datetime.datetime.fromisoformat(re.sub('[Zz]$', '+00:00', text))
        if time.tzinfo is None:
            time = time.replace(tzinfo=datetime.timezone.utc)
        return time.astimezone(datetime.timezone.utc)
    except (ValueError, OverflowError):
        return None


def get_program_name(executable):
    """
    Returns the name of a game without the extension of Windows programs
    """
    return re.sub(r'\.exe$', '', executable, flags=re.IGNORECASE)


def count_cheats(rows):
    """
    Returns the number of values in the rows of a JSON file, which can have other rows below them
    """
    count = 0
    rows = list(rows)
    while rows:
        row = rows.pop()
        if isinstance(row, dict):
            count += row.get('type') not in (cheattable.GROUP, cheattable.SCRIPT)
            children = row.get('cheats')
            rows += children if isinstance(children, list) else []
        else: # the first version of the format
            count += 1
    return count


def remove_candidates(data):
    """
    Returns the contents of a file without the other possible pointers of its entries. They are only
    useful for finding a permanent address. The contents are not changed if there are none.
    """
    try:
        root = cheattable.parse_root(data)
    except TableError:
        pass # it is JSON or damaged
    else:
        if not cheattable.remove_candidates(root):
            return data
        signature = root.find('Signature')
        if signature is not None: # it is for the old contents
            root.remove(signature)
        return cheattable.root_to_bytes(root)
    try:
        contents = json.loads(data)
    except (ValueError, RecursionError):
        return data
    has_changed = False
    rows = [contents] # the file has its rows under the same name as a row
    while rows:
        row = rows.pop()
        if isinstance(row, dict):
            if row is not contents and 'candidates' in row:
                del row['candidates']
                has_changed = True
            children = row.get('cheats')
            rows += children if isinstance(children, list) else []
    return json.dumps(contents).encode() if has_changed else data


def read_lua(path):
    """
    Returns the Lua code of a file. Raises TableError or OSError.
    """
    if is_table_file(path):
        return cheattable.CheatTable.load(path).lua
    lua = read_json(path).get('lua')
    return lua if isinstance(lua, str) else ''


class FileInfo():
    """
    What the library shows about a file. Raises OSError if the file does not exist.
    """
    def __init__(self, path):
        self.path = path
        self.name = os.path.basename(path)
        self.version = ''
        self.store = ''
        self.cheats = None
        self.note = ''
        self.executable = ''
        self.error = None
        # there may be no dates in the file, and Linux does not tell when it was created
        stat = os.stat(path)
        self.created = self.updated = datetime.datetime.fromtimestamp(stat.st_mtime, datetime.timezone.utc)
        try:
            self._read()
        except (OSError, TableError) as e:
            self.error = str(e)

    def _read(self):
        if is_table_file(self.path):
            table = cheattable.CheatTable.load(self.path)
            info = table.info
            self.cheats = sum(entry.kind == cheattable.VALUE for i in table.entries for entry in i.walk())
            self.executable = info.get('executable', '')
        else:
            data = read_json(self.path)
            executable = get_object(data, 'executable')
            info = {**get_object(data, 'metadata'), 'version': executable.get('version'),
                    'store': executable.get('store')}
            self.cheats = count_cheats(data.get('cheats', data.get('cheat_list')))
            self.executable = get_text(executable, 'name')
        self.version = clean_version(get_text(info, 'version'))
        self.store = clean_store(get_text(info, 'store'))
        self.note = get_text(info, 'note')
        self.updated = parse_time(get_text(info, 'updated')) or self.updated
        self.created = parse_time(get_text(info, 'created')) or min(self.created, self.updated)


class TextFile():
    """
    The contents of a file as a text to edit. Raises TableError if it is not a text, and OSError.
    """
    def __init__(self, files, path):
        self._library = files
        self.path = path
        if os.path.getsize(path) > cheattable.MAX_FILE_SIZE:
            raise TableError(_('This file is too large.'))
        self._data = self._read()
        self._encoding = 'utf-8'
        for encoding, marks in (('utf-8-sig', (codecs.BOM_UTF8,)),
                                ('utf-16', (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))):
            if self._data.startswith(marks):
                self._encoding = encoding
        try:
            text = self._data.decode(self._encoding)
        except UnicodeDecodeError:
            text = '\0'
        if '\0' in text: # a text widget cannot show it
            raise TableError(_('This file cannot be edited as text.'))
        self._has_crlf = '\r\n' in text
        self.text = self._split_json(text.replace('\r\n', '\n'))

    def _read(self):
        with open(self.path, 'rb') as f:
            return f.read()

    # Game Conqueror writes JSON as a single line, which nobody can edit
    @staticmethod
    def _split_json(text):
        if '\n' in text.strip():
            return text
        try:
            return json.dumps(json.loads(text), indent=2) + '\n'
        except (ValueError, RecursionError):
            return text

    def was_changed(self):
        """
        Did something else change the file after it was read or written here? Raises OSError.
        """
        return self._read() != self._data

    def write(self, text):
        """
        Replaces the contents of the file. Raises OSError.
        """
        text = text.replace('\r\n', '\n')
        data = (text.replace('\n', '\r\n') if self._has_crlf else text).encode(self._encoding)
        self._library.write(self.path, data)
        self._data = data


class Library():
    """
    A directory with files, and with a directory of files for every executable

    owner: (user id, group id) of everything that is written, None for those of this process
    """
    def __init__(self, root, owner=None):
        self.root = os.path.realpath(root)
        self.owner = owner

    @classmethod
    def of_user(cls):
        user = misc.get_starting_user()
        return cls(os.path.join(misc.get_user_data_dir(), 'gameconqueror', 'cheats'),
                   (user.pw_uid, user.pw_gid) if user else None)

    # Paths

    def get_group(self, path):
        """
        Returns the name of the directory below the library, '' for the library itself, and
        None if the file is not in the library
        """
        directory = os.path.dirname(path)
        if not path.lower().endswith(EXTENSIONS):
            return None
        if directory == self.root:
            return ''
        return os.path.basename(directory) if os.path.dirname(directory) == self.root else None

    def contains(self, path):
        return self.get_group(path) is not None

    @staticmethod
    def get_group_name(executable):
        """
        Returns the name of the directory for an executable
        """
        return misc.clean_file_name(executable or '')

    # The root may do anything, so it must not be led to other places by symbolic links
    def _check(self, path):
        directory = os.path.dirname(path)
        if os.path.islink(path) or (directory != self.root and os.path.islink(directory)):
            raise OSError(_('Symbolic links in the library are not supported: %s') % (path,))

    @staticmethod
    def find_free_path(directory, name, extension):
        """
        Returns a path that is not in use. The extension does not make a name different.
        """
        number = 0
        while True:
            stem = name if not number else '%s [%d]' % (name, number)
            if not any(os.path.lexists(os.path.join(directory, stem + i)) for i in EXTENSIONS + (extension,)):
                return os.path.join(directory, stem + extension)
            number += 1

    def get_new_path(self, executable, version, extension):
        """
        Returns the path for a new file

        executable: name of the program, or None
        """
        group = self.get_group_name(executable)
        name = self.suggest_name(executable, version) if group else DEFAULT_NAME
        return self.find_free_path(os.path.join(self.root, group), name, extension)

    @staticmethod
    def suggest_name(executable, version):
        """
        Returns the name of a file without its extension
        """
        return misc.clean_file_name(' '.join((get_program_name(executable or DEFAULT_NAME), version)).strip()) \
            or DEFAULT_NAME

    def list_files(self):
        """
        Returns the paths of all files
        """
        paths = []
        def add(directory, has_groups):
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if entry.name.startswith('.'):
                            continue
                        if has_groups and entry.is_dir(follow_symlinks=False):
                            add(entry.path, False)
                        elif entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(EXTENSIONS):
                            paths.append(entry.path)
            except OSError:
                pass # there are no files yet, or it cannot be read
        add(self.root, True)
        return paths

    # Changes, all of them raise OSError

    def _make_directory(self, path):
        if os.path.isdir(path):
            return
        self._make_directory(os.path.dirname(path))
        os.mkdir(path)
        if self.owner and os.geteuid() == 0:
            os.chown(path, *self.owner, follow_symlinks=False)

    def write(self, path, data):
        """
        Writes a file, which can also be outside of the library. That one keeps its owner.
        """
        if not self.contains(path):
            write_file(path, data)
            return
        self._check(path)
        self._make_directory(os.path.dirname(path))
        write_file(path, data, self.owner)

    @staticmethod
    def _read(path):
        with open(path, 'rb') as f:
            return f.read()

    def rename(self, path, name):
        """
        Returns the new path, which has the same extension
        """
        stem = misc.clean_file_name(re.sub(r'\.(json|ct)$', '', name.strip(), flags=re.IGNORECASE))
        if not stem:
            raise OSError(_('This name is not possible.'))
        new_path = os.path.join(os.path.dirname(path), stem + os.path.splitext(path)[1])
        if new_path != path:
            if os.path.lexists(new_path):
                raise OSError(_('There is already a file with the name "%s".') % (os.path.basename(new_path),))
            os.rename(path, new_path)
        return new_path

    def import_file(self, path, executable=None):
        """
        Copies a file into the library and returns the path of the copy. Also raises TableError.

        executable: name of the program for the copy, None for the one in the file
        """
        info = FileInfo(path)
        if info.error:
            raise TableError(info.error)
        name = misc.clean_file_name(os.path.splitext(info.name)[0]) or DEFAULT_NAME
        if executable is None:
            data = self._read(path)
        else:
            data = self._change_info(path, {'executable': executable})
        directory = self._get_directory(info.executable if executable is None else executable)
        new_path = self.find_free_path(directory, name, '.ct' if is_table_file(path) else '.json')
        self.write(new_path, data)
        return new_path

    # Return the directory for a program, raise OSError if its name cannot be one
    def _get_directory(self, executable):
        group = self.get_group_name(executable)
        if executable.strip() and not group:
            raise OSError(_('This name is not possible.'))
        return os.path.join(self.root, group) if group else self.root

    def set_executable(self, path, executable):
        """
        Changes the name of the program in a file, '' for none. A file in the library is also moved
        to the directory of the program. Returns the new path. Also raises TableError.
        """
        directory = self._get_directory(executable)
        if self.contains(path):
            self._check(path)
            self._check(os.path.join(directory, os.path.basename(path)))
        info = FileInfo(path)
        if info.error:
            raise TableError(info.error)
        if executable.strip() != info.executable:
            self.set_info(path, executable=executable)
        if not self.contains(path) or directory == os.path.dirname(path):
            return path
        self._make_directory(directory)
        stem, extension = os.path.splitext(os.path.basename(path))
        new_path = self.find_free_path(directory, stem, extension)
        os.rename(path, new_path)
        self._delete_empty_group(path)
        return new_path

    def duplicate(self, path):
        """
        Returns the path of the copy
        """
        self._check(path)
        stem, extension = os.path.splitext(os.path.basename(path))
        new_path = self.find_free_path(os.path.dirname(path), re.sub(r' \[\d+\]$', '', stem), extension)
        self.write(new_path, self._read(path))
        return new_path

    def delete(self, path):
        """
        Deletes a file, and its directory if that is empty then
        """
        os.unlink(path)
        self._delete_empty_group(path)

    # path: a file that is not there anymore
    def _delete_empty_group(self, path):
        if self.get_group(path):
            try:
                os.rmdir(os.path.dirname(path))
            except OSError:
                pass # it has other files

    def export(self, path, new_path, data=None):
        """
        Writes a copy of a file without the other possible pointers of its entries

        data: the contents for the copy if they are not the same, e.g. in another format
        """
        if os.path.realpath(path) != os.path.realpath(new_path):
            write_file(new_path, remove_candidates(self._read(path) if data is None else data), self.owner)

    def set_info(self, path, **changes):
        """
        Changes the `version`, the `store`, the `note` or the `executable` in a file and nothing
        else but the dates. Also raises TableError.
        """
        self.write(path, self._change_info(path, changes))

    def set_lua(self, path, lua):
        """
        Changes the Lua code in a file and nothing else but the dates. Also raises TableError.
        """
        self.write(path, self._change_info(path, {}, lua))

    # Return the new contents of the file
    @staticmethod
    def _change_info(path, changes, lua=None):
        old = FileInfo(path)
        if old.error:
            raise TableError(old.error)
        changes = {name: text.strip() for name, text in changes.items()}
        dates = {'created': format_time(old.created), 'updated': get_time()}
        # the address is the one of the old program
        is_other = changes.get('executable', old.executable).lower() != old.executable.lower()
        if is_table_file(path):
            root = cheattable.read_root(path)
            address = {'base_address': ''} if is_other else {}
            cheattable.set_info(root, {**cheattable.get_info(root), **dates, **address, **changes})
            if lua is not None:
                cheattable.set_lua(root, lua)
            signature = root.find('Signature')
            if signature is not None: # it is for the old contents
                root.remove(signature)
            return cheattable.root_to_bytes(root)
        contents = read_json(path)
        # the first version of the format has no metadata
        metadata = {'version': 1, **get_object(contents, 'metadata'), **dates}
        if 'note' in changes:
            metadata['note'] = changes['note']
        contents['metadata'] = metadata
        if lua is not None:
            contents.pop('lua', None)
            if lua.strip():
                contents['lua'] = lua
                if metadata['version'] == SIMPLE_LIST_VERSION: # older programs would ignore the code
                    metadata['version'] = LIST_VERSION
        if not changes.keys().isdisjoint(('version', 'store', 'executable')):
            executable = {'name': None, 'base_address': None, 'version': DEFAULT_GAME_VERSION,
                          **get_object(contents, 'executable')}
            if 'version' in changes:
                executable['version'] = changes['version'] or DEFAULT_GAME_VERSION
            if 'store' in changes:
                executable['store'] = changes['store']
                if not changes['store']:
                    del executable['store']
            if 'executable' in changes:
                executable['name'] = changes['executable'] or None
            if is_other:
                executable['base_address'] = None
            contents['executable'] = executable
        return json.dumps(contents).encode()
