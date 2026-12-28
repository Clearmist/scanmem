"""
    Find the version of a game and the store that it comes from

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

import collections
import glob
import json
import lzma
import os
import re
import stat
import struct
import zlib

import misc
import peicon

# The files belong to other programs, and may be damaged or malicious while we
# may be running as root. So everything that is read from them has a limit.
MAX_TEXT_BYTES = 4 << 20
MAX_REGISTRY_BYTES = 64 << 20
MAX_INDEX_BYTES = 64 << 20    # of an archive, 200000 files take 15 MB
MAX_UNITY_BYTES = 1 << 20     # the settings of the player are in the first few KB
MAX_FILES = 1000              # that are looked at in a directory
MAX_ARCHIVES = 8
MAX_PARENTS = 6               # of the program, they are searched for files of the store
MAX_VERSION_LENGTH = 64

# programs of the distribution are not games from a store
SYSTEM_DIRS = re.compile(r'/(usr|bin|sbin|lib\w*|app|snap|nix|dev|proc|sys)/')
STEAM_DIR = re.compile(r'(.*/steamapps)/common/([^/]+)', re.IGNORECASE)

# what the tools of developers start with, so it is rarely the version of a game
DEFAULT_VERSION = re.compile(r'(0(\.0)+|0\.1(\.0)*|1(\.0)*|1\.0\.0\.1)$')
# a text file could have anything, so it has to look like a version
PLAIN_VERSION = re.compile(r'v?\d+(\.\d+)+[\w.+-]*$', re.IGNORECASE)
# these describe the engine and not the game
UNREAL_VERSION = re.compile(r'\+\+UE|UE\d+-|.*-CL-0$|\d+\.\d+\.\d+-\d+\+', re.IGNORECASE)
ENGINE_PRODUCTS = re.compile(r'(Godot Engine|Electron|nwjs|NW\.js|BootstrapPackagedGame|Unreal Engine|Python|'
                             r'Java\(TM\)|OpenJDK|Easy Anti-Cheat)', re.IGNORECASE)

# names in the variable STORE of umu -> names of library.STORES
UMU_STORES = {'amazon': 'amazon', 'battlenet': 'battlenet', 'ea': 'ea', 'egs': 'epic', 'gog': 'gog',
              'itchio': 'itch', 'steam': 'steam', 'ubisoft': 'ubisoft'}
# files in the directory of a game -> its store
STORE_FILES = (('goggame-*.info', 'gog'), ('.egstore', 'epic'), ('.itch', 'itch'), ('fuel.json', 'amazon'),
               ('uplay_install.state', 'ubisoft'), ('.build.info', 'battlenet'),
               ('__Installer/installerdata.xml', 'ea'))

# what the readers may raise for files that are damaged or in an unknown format
READ_ERRORS = (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError, struct.error,
               zlib.error, lzma.LZMAError, RecursionError, MemoryError, StopIteration)


# version, store: '' if it is not known, `store` is one of library.STORES
GameInfo = collections.namedtuple('GameInfo', ('version', 'store'), defaults=('', ''))


def find_game_info(process):
    """
    Returns the GameInfo of a processlist.Process
    """
    if process.windows_name:
        path = None if process.is_windows_system else process.windows_exe
    else:
        path = process.exe
    if not path or not path.startswith('/') or SYSTEM_DIRS.match(path):
        return GameInfo()
    # Proton runs games in a container, where paths can be different
    root = '/proc/%d/root' % (process.pid,)
    if not os.path.exists(root + path):
        root = ''
    return Game(path, root, _read_environment(process.pid), process.argv).get_info()


# Files

def _open(path):
    # do not wait if it is a pipe
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError('not a file')
    return open(fd, 'rb')

def _read_text(path, limit=MAX_TEXT_BYTES):
    with _open(path) as fh:
        return fh.read(limit).decode('utf-8-sig', 'replace')

def _read_json(path):
    return json.loads(_read_text(path))

def _read_at(fh, offset, size):
    if size > MAX_INDEX_BYTES or offset < 0 or size < 0:
        raise ValueError('too large')
    fh.seek(offset)
    data = fh.read(size)
    if len(data) != size:
        raise ValueError('truncated')
    return data

# Return the paths that match, `pattern` is relative to the directory
def _find(directory, pattern):
    paths = glob.iglob(os.path.join(glob.escape(directory), pattern))
    return sorted(path for path, _i in zip(paths, range(MAX_FILES)))

def _read_environment(pid):
    try:
        with open('/proc/%d/environ' % (pid,), 'rb') as fh:
            data = fh.read(MAX_TEXT_BYTES)
    except OSError:
        return {}
    return dict(i.split('=', 1) for i in os.fsdecode(data).split('\0') if '=' in i)

# Return a version as a single line of text, '' if it cannot be one
def _clean_version(version):
    version = str(version or '').strip()
    if len(version) > MAX_VERSION_LENGTH or not version.isprintable() or not re.search(r'\d', version):
        return ''
    # the resources of Windows programs often have '1, 2, 0, 0'
    return re.sub(r'\s*,\s*', '.', version)


# Formats

def _decompress_lz4(data, size):
    out = bytearray()
    pos = 0
    def read_length(length):
        nonlocal pos
        if length == 15:
            while True:
                byte = data[pos]
                pos += 1
                length += byte
                if byte != 255:
                    break
        return length
    while pos < len(data):
        token = data[pos]
        pos += 1
        length = read_length(token >> 4)
        out += data[pos:pos + length]
        pos += length
        if pos >= len(data):
            break # the last sequence has no match
        distance = data[pos] | data[pos + 1] << 8
        pos += 2
        length = read_length(token & 15) + 4
        start = len(out) - distance
        if distance == 0 or start < 0 or len(out) + length > size:
            raise ValueError('bad data')
        if distance >= length:
            out += out[start:start + length]
        else: # it repeats itself
            out += (bytes(out[start:]) * (length // distance + 1))[:length]
    return bytes(out)

# Decompress a block of a Unity archive, only up to MAX_INDEX_BYTES
def _decompress_unity(data, size, method):
    if size > MAX_INDEX_BYTES:
        raise ValueError('too large')
    if method == 0:
        return data
    if method in (2, 3):
        return _decompress_lz4(data, size)
    if method != 1:
        raise ValueError('unknown compression')
    properties, dictionary = struct.unpack_from('<BI', data)
    if dictionary > MAX_INDEX_BYTES:
        raise ValueError('too large')
    rest, lc = divmod(properties, 9)
    pb, lp = divmod(rest, 5)
    decompressor = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[
        {'id': lzma.FILTER_LZMA1, 'dict_size': dictionary, 'lc': lc, 'lp': lp, 'pb': pb}])
    return decompressor.decompress(data[5:], size)

def _align(number, size):
    return (number + size - 1) // size * size

def _read_c_string(data, pos):
    end = data.index(b'\0', pos)
    return data[pos:end], end + 1

def read_unity_archive(fh, name):
    """
    Returns the start of a file in an archive such as data.unity3d
    """
    header = fh.read(256)
    signature, pos = _read_c_string(header, 0)
    if signature != b'UnityFS':
        raise ValueError('not an archive')
    format_version = struct.unpack_from('>I', header, pos)[0]
    for _i in range(2): # versions of Unity
        _text, pos = _read_c_string(header, pos + 4 if _i == 0 else pos)
    _size, packed_size, size, flags = struct.unpack_from('>Q3I', header, pos)
    pos += 20
    if format_version >= 7:
        pos = _align(pos, 16)
    if flags & 0x80: # the list of blocks is at the end
        info = _read_at(fh, os.fstat(fh.fileno()).st_size - packed_size, packed_size)
    else:
        info = _read_at(fh, pos, packed_size)
        pos += packed_size
    if flags & 0x200:
        pos = _align(pos, 16)
    info = _decompress_unity(info, size, flags & 0x3f)

    count = struct.unpack_from('>I', info, 16)[0]
    blocks = [struct.unpack_from('>IIH', info, 20 + i * 10) for i in range(count)]
    entry = 20 + count * 10
    count = struct.unpack_from('>I', info, entry)[0]
    entry += 4
    for _i in range(count):
        start, size, _flags = struct.unpack_from('>QQI', info, entry)
        path, entry = _read_c_string(info, entry + 20)
        if path == name:
            break
    else:
        raise ValueError('not in the archive')

    size = min(size, MAX_UNITY_BYTES)
    data = b''
    offset = 0 # of the block in the unpacked data
    for block_size, packed_size, flags in blocks:
        if offset + block_size > start:
            method = flags & 0x3f
            if method == 1 and block_size > MAX_UNITY_BYTES: # everything can be in one block
                packed_size = min(packed_size, 2 * MAX_UNITY_BYTES)
                block_size = min(block_size, max(start - offset, 0) + MAX_UNITY_BYTES)
            block = _decompress_unity(_read_at(fh, pos, packed_size), block_size, method)
            data += block[max(start - offset, 0):]
            if len(data) >= size:
                break
        offset += block_size
        pos += packed_size
    return data[:size]

def parse_unity_version(data):
    """
    Returns the version of a game from the start of its globalgamemanagers

    The layout depends on the version of Unity. But the category for the Mac App Store always has
    the same prefix. Texts that follow each other come after it. They are the versions for visionOS
    and tvOS if this Unity has those, and then the one of the game.
    """
    category = re.search(rb'public\.app-category\.[\w-]+', data)
    if not category:
        return ''
    # the texts are aligned like the length before them
    pos = _align(category.end() - category.start(), 4) + category.start()
    end = min(pos + 1024, len(data) - 4)
    def read_string(pos):
        length = struct.unpack_from('<I', data, pos)[0]
        text = data[pos + 4:pos + 4 + length]
        is_text = 0 < length <= MAX_VERSION_LENGTH and re.fullmatch(rb'[\x20-\x7e]+', text) and len(text) == length
        return (text.decode(), pos + 4 + _align(length, 4)) if is_text else (None, pos)
    while pos < end:
        text, next_pos = read_string(pos)
        if text is None:
            pos += 4
            continue
        while text is not None and next_pos < len(data) - 4:
            version, pos = text, next_pos
            text, next_pos = read_string(pos)
        return version if text is None else ''
    return ''

def read_godot_settings(fh):
    """
    Returns the contents of project.binary from a .pck file, or from a program that contains one
    """
    start = 0
    if fh.read(4) != b'GDPC':
        end = os.fstat(fh.fileno()).st_size
        size, magic = struct.unpack('<Q4s', _read_at(fh, end - 12, 12))
        start = end - 12 - size
        if magic != b'GDPC' or _read_at(fh, start, 4) != b'GDPC':
            raise ValueError('no pack')
    pack_format = struct.unpack('<I', _read_at(fh, start + 4, 4))[0]
    pos = start + 20
    flags, base = 0, 0
    if pack_format >= 2:
        flags, base = struct.unpack('<IQ', _read_at(fh, pos, 12))
        pos += 12
        if flags & 2 or pack_format >= 3:
            base += start
    if flags & 1:
        raise ValueError('encrypted')
    if pack_format >= 3:
        pos = start + struct.unpack('<Q', _read_at(fh, pos, 8))[0]
    else:
        pos += 64
    count = struct.unpack('<I', _read_at(fh, pos, 4))[0]
    fh.seek(pos + 4)
    index = fh.read(min(count * 400, MAX_INDEX_BYTES))
    pos = 0
    for _i in range(count):
        length = struct.unpack_from('<I', index, pos)[0]
        path = index[pos + 4:pos + 4 + length].rstrip(b'\0')
        offset, size = struct.unpack_from('<QQ', index, pos + 4 + length)
        if path in (b'res://project.binary', b'project.binary'):
            return _read_at(fh, base + offset, min(size, MAX_TEXT_BYTES))
        pos += 4 + length + 32 + (4 if pack_format >= 2 else 0)
    raise ValueError('no settings')

def parse_godot_version(data):
    """
    Returns the version of a game from its project.binary
    """
    name = b'application/config/version'
    pos = data.find(struct.pack('<I', len(name)) + name)
    if not data.startswith(b'ECFG') or pos < 0:
        return ''
    pos += 4 + len(name)
    _size, kind, length = struct.unpack_from('<3I', data, pos)
    return data[pos + 12:pos + 12 + length].decode('utf-8', 'replace') if kind == 4 else '' # a string

PAK_MAGIC = struct.pack('<I', 0x5A6F12E1)

def read_unreal_file(fh, name):
    """
    Returns the contents of the first file with this name in a .pak file. Only the compression
    with zlib is supported, which is the usual one of Unreal Engine 4.
    """
    end = os.fstat(fh.fileno()).st_size
    footer = _read_at(fh, max(0, end - 256), min(256, end))
    pos = footer.rindex(PAK_MAGIC)
    pak_format, index_offset, index_size = struct.unpack_from('<IQQ', footer, pos + 4)
    if pak_format >= 4 and footer[pos - 1]:
        raise ValueError('encrypted')
    index = _read_at(fh, index_offset, index_size)

    if pak_format < 10:
        # the path is followed by a copy of the header of the file
        entry = index.index(b'/' + name + b'\0') + len(name) + 2
        offset = struct.unpack_from('<Q', index, entry)[0]
    else:
        # the names are in another index, which has the positions of the entries in this one
        pos = 4 + struct.unpack_from('<I', index)[0] + 4 + 8
        for _i in range(2): # the first one only has hashes of the names
            has_index = struct.unpack_from('<I', index, pos)[0]
            pos += 4
            if has_index:
                names_offset, names_size = struct.unpack_from('<QQ', index, pos)
                pos += 16 + 20
        if not has_index:
            raise ValueError('no names')
        names = _read_at(fh, names_offset, names_size)
        text = struct.pack('<I', len(name) + 1) + name + b'\0'
        entry = struct.unpack_from('<i', names, names.index(text) + len(text))[0]
        if entry < 0:
            raise ValueError('unknown entry')
        entry += pos + 4
        bits = struct.unpack_from('<I', index, entry)[0]
        entry += 8 if bits & 0x3f == 0x3f else 4
        offset = struct.unpack_from('<I' if bits >> 31 else '<Q', index, entry)[0]

    fh.seek(offset)
    header = fh.read(4096) # enough for the positions of 250 compressed blocks
    _offset, size, _unpacked_size, method = struct.unpack_from('<3QI', header)
    pos = 28 + (8 if pak_format < 2 else 0) + 20 # there was a time, and there is a hash
    if method == 0:
        if pak_format >= 3:
            if header[pos] & 1:
                raise ValueError('encrypted')
            pos += 5
        return _read_at(fh, offset + pos, min(size, MAX_TEXT_BYTES))
    if pak_format >= 8:
        # only format 9 has one more flag before the names
        names = footer[footer.rindex(PAK_MAGIC) + (45 if pak_format == 9 else 44):]
        if names[(method - 1) * 32:method * 32].rstrip(b'\0').lower() != b'zlib':
            raise ValueError('unknown compression')
    elif method != 1 or pak_format < 3:
        raise ValueError('unknown compression')
    count = struct.unpack_from('<I', header, pos)[0]
    if header[pos + 4 + count * 16] & 1:
        raise ValueError('encrypted')
    data = b''
    for i in range(count):
        start, stop = struct.unpack_from('<QQ', header, pos + 4 + i * 16)
        if pak_format >= 5:
            start, stop = start + offset, stop + offset
        data += zlib.decompressobj().decompress(_read_at(fh, start, stop - start), MAX_TEXT_BYTES)
        if len(data) > MAX_TEXT_BYTES:
            raise ValueError('too large')
    return data

def parse_unreal_version(data):
    """
    Returns the version of a game from its DefaultGame.ini
    """
    encoding = 'utf-16' if data.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
    match = re.search(r'^\s*ProjectVersion\s*=\s*"?([^"\r\n]*)', data.decode(encoding, 'replace'), re.MULTILINE)
    return match.group(1) if match else ''


# Games

class Game():
    """
    The files of a game

    path: of the program that is running, as this process sees it
    root: what has to be in front of the path to open it from here
    environment, argv: of the process
    """
    def __init__(self, path, root='', environment=None, argv=()):
        self.path = os.path.normpath(path)
        self.root = root
        self.environment = environment or {}
        self.argv = argv
        self.program = os.path.normpath(root + self.path)
        self.directory = os.path.dirname(self.program)
        self.stem = os.path.splitext(os.path.basename(path))[0]
        # the directories that can belong to the game, the closest one first
        steam = STEAM_DIR.match(self.path)
        self.steam_dir = steam.groups() if steam else None
        top = steam.group(0) if steam else ''
        self.parents = []
        directory = os.path.dirname(self.path)
        while directory not in ('/', misc.get_user_home()) and len(self.parents) < MAX_PARENTS \
                and len(directory) >= len(top):
            self.parents.append(os.path.normpath(root + directory))
            directory = os.path.dirname(directory)

    def get_info(self):
        store, store_version = self._find_store()
        found = [store_version]
        is_engine = False
        for read in (self._read_unity, self._read_godot, self._read_unreal, self._read_source, self._read_renpy,
                     self._read_javascript):
            try:
                versions = read()
            except READ_ERRORS:
                continue
            if versions is not None:
                is_engine = True
                # an engine without a version still tells that the one of the program is useless
                found = versions + found
                break
        found = [_clean_version(version) for version in found]
        if not is_engine:
            found += [i for i in self._read_program_versions() if not DEFAULT_VERSION.match(i)]
        found += [self._read_version_file()]
        found = [i for i in found if i]
        best = next((i for i in found if not DEFAULT_VERSION.match(i)), '')
        build = self._read_steam_build() if not best else ''
        return GameInfo(best or build or next(iter(found), ''), store)

    # Stores

    # Return the store and the version that it installed, both can be ''
    def _find_store(self):
        if self.steam_dir:
            return 'steam', ''
        for find in (self._find_in_launchers, self._find_store_files):
            try:
                store, version = find()
            except READ_ERRORS:
                continue
            if store:
                return store, version
        return UMU_STORES.get(self.environment.get('STORE', '').lower(), ''), ''

    # Heroic and the programs that it uses
    def _find_in_launchers(self):
        home = misc.get_user_home()
        configs = [os.path.join(home, '.config')]
        configs += [os.path.join(home, '.var/app/com.heroicgameslauncher.hgl/config')]
        path = os.path.realpath(self.path)
        best = (0, '', '')
        for config in configs:
            for name, store in (('heroic/gog_store/installed.json', 'gog'),
                                ('heroic/legendaryConfig/legendary/installed.json', 'epic'),
                                ('legendary/installed.json', 'epic'),
                                ('heroic/nile_config/nile/installed.json', 'amazon'),
                                ('nile/installed.json', 'amazon')):
                try:
                    games = _read_json(os.path.join(config, name))
                    if store == 'gog':
                        games = games['installed']
                    for game in games.values() if isinstance(games, dict) else games:
                        directory = game.get('install_path') or game.get('path')
                        if game.get('is_dlc') or not directory:
                            continue
                        directory = os.path.realpath(directory)
                        # additional content has the same path, but no program
                        rank = len(directory) * 2 + bool(game.get('executable'))
                        if path.startswith(directory + '/') and rank > best[0]:
                            best = (rank, store, game.get('version') or '')
                except READ_ERRORS:
                    continue # it is not installed
        return best[1:]

    def _find_store_files(self):
        for directory in self.parents:
            for pattern, store in STORE_FILES:
                paths = _find(directory, pattern)
                if not paths:
                    continue
                read = {'gog': self._read_gog_version, 'epic': self._read_epic_version,
                        'battlenet': self._read_battlenet_version}.get(store)
                try:
                    return store, read(directory, paths) if read else ''
                except READ_ERRORS:
                    return store, ''
            # the installers of GOG for Linux: name, version and number of the build
            path = os.path.join(directory, 'gameinfo')
            if os.path.isfile(path) and os.path.isdir(os.path.join(directory, 'game')):
                lines = _read_text(path).splitlines()
                return 'gog', lines[1] if len(lines) > 1 else ''
        return '', ''

    # Return the directories that can have the files of Windows
    def _get_prefixes(self):
        prefix = self.environment.get('WINEPREFIX')
        if not prefix and '/drive_c/' in self.path:
            prefix = self.path.split('/drive_c/')[0]
        return [os.path.normpath(self.root + prefix)] if prefix and prefix.startswith('/') else []

    # The files of the game do not have it, but its installer adds it to the registry
    def _read_gog_version(self, _directory, paths):
        ids = {re.sub(r'\D', '', os.path.basename(path)) for path in paths}
        # the other ones are for additional content
        games = [i for i in ids if str(_read_json(next(p for p in paths if i in p)).get('rootGameId', i)) == i]
        for prefix in self._get_prefixes():
            registry = _read_text(os.path.join(prefix, 'system.reg'), MAX_REGISTRY_BYTES)
            for game in games:
                match = re.search(r'^\[Software\\\\(?:Wow6432Node\\\\)?GOG\.com\\\\Games\\\\%s\].*((?:\n(?!\[).*)*)'
                                  % (game,), registry, re.MULTILINE | re.IGNORECASE)
                version = match and re.search(r'^"ver"="(.*)"$', match.group(1), re.MULTILINE | re.IGNORECASE)
                if version:
                    return version.group(1)
        return ''

    # The launcher of Epic Games has a file for every game
    def _read_epic_version(self, directory, _paths):
        name = os.path.basename(directory).lower()
        for prefix in self._get_prefixes():
            for path in _find(prefix, 'drive_c/ProgramData/Epic/EpicGamesLauncher/Data/Manifests/*.item'):
                item = _read_json(path)
                if re.split(r'[/\\]', item['InstallLocation'].rstrip('/\\'))[-1].lower() == name:
                    return item.get('AppVersionString', '')
        return ''

    # A table with a row for every region
    @staticmethod
    def _read_battlenet_version(_directory, paths):
        rows = [line.split('|') for line in _read_text(paths[0]).splitlines() if line]
        names = [name.split('!')[0] for name in rows[0]]
        rows = [dict(zip(names, row)) for row in rows[1:]]
        return max(rows, key=lambda row: row.get('Active') == '1')['Version']

    # Steam does not know the version, but the number of the build is another one after every update
    def _read_steam_build(self):
        if not self.steam_dir:
            return ''
        for root in dict.fromkeys((self.root, '')):
            for path in _find(root + self.steam_dir[0], 'appmanifest_*.acf'):
                try:
                    # the first one is the right one if a name is there more than once
                    values = dict(reversed(re.findall(r'^\s*"(\w+)"\s+"([^"]*)"', _read_text(path), re.MULTILINE)))
                except READ_ERRORS:
                    continue
                if values.get('installdir', '').lower() == self.steam_dir[1].lower() and values.get('buildid'):
                    return 'build ' + values['buildid']
        return ''

    # Engines. These return None if the game does not use it, or a list of versions.

    def _read_unity(self):
        directories = [os.path.join(self.directory, self.stem + '_Data')]
        if not os.path.isdir(directories[0]):
            directories = _find(self.directory, '*_Data')
        for directory in directories:
            for name in ('globalgamemanagers', 'mainData', 'data.unity3d'):
                path = os.path.join(directory, name)
                if not os.path.isfile(path):
                    continue
                try:
                    with _open(path) as fh:
                        data = read_unity_archive(fh, b'globalgamemanagers') if name == 'data.unity3d' \
                            else fh.read(MAX_UNITY_BYTES)
                    return [parse_unity_version(data)]
                except READ_ERRORS:
                    return []
        return None

    def _read_godot(self):
        paths = [os.path.join(self.directory, self.stem + '.pck')]
        paths += [i for i in _find(self.directory, '*.pck')[:MAX_ARCHIVES] if i not in paths] + [self.program]
        for path in paths:
            try:
                with _open(path) as fh:
                    settings = read_godot_settings(fh)
            except READ_ERRORS:
                continue
            # many games only set the version of their Windows program
            return [parse_godot_version(settings)] + self._read_program_versions()
        return None

    def _read_unreal(self):
        # the program is in Name/Binaries/Win64
        if os.path.basename(os.path.dirname(self.directory)).lower() != 'binaries':
            return None
        directory = os.path.dirname(os.path.dirname(self.directory))
        if not os.path.isdir(os.path.join(directory, 'Content')):
            return None
        versions = []
        path = os.path.join(directory, 'Config', 'DefaultGame.ini')
        try:
            with _open(path) as fh:
                versions.append(parse_unreal_version(fh.read(MAX_TEXT_BYTES)))
        except READ_ERRORS:
            pass
        # updates can be in separate files, which end with _P
        paths = sorted(_find(directory, 'Content/Paks/*.pak'), key=lambda i: not i.lower().endswith('_p.pak'))
        for path in paths[:MAX_ARCHIVES] if not versions else ():
            try:
                with _open(path) as fh:
                    versions.append(parse_unreal_version(read_unreal_file(fh, b'DefaultGame.ini')))
                break
            except READ_ERRORS:
                continue
        return versions + self._read_program_versions()

    # Source has a file for every game in its directory
    def _read_source(self):
        for directory in self.parents:
            paths = _find(directory, '*/steam.inf') or _find(directory, 'steam.inf')
            if paths:
                path = next((i for i in paths if os.path.basename(os.path.dirname(i)) in self.argv), paths[0])
                match = re.search(r'^\s*PatchVersion\s*=\s*(\S+)', _read_text(path), re.MULTILINE)
                return [match.group(1) if match else '']
        return None

    def _read_renpy(self):
        for directory in self.parents:
            if not all(os.path.isdir(os.path.join(directory, name)) for name in ('renpy', 'game')):
                continue
            for path in _find(directory, 'game/options.rpy'):
                match = re.search(r'^\s*(?:define\s+)?config\.version\s*=\s*["\'](.+?)["\']', _read_text(path),
                                  re.MULTILINE)
                return [match.group(1) if match else '']
            return []
        return None

    # Electron and NW.js
    def _read_javascript(self):
        for name in ('resources/app/package.json', 'package.json'):
            path = os.path.join(self.directory, name)
            if os.path.isfile(path):
                return [_read_json(path).get('version')]
        path = os.path.join(self.directory, 'resources', 'app.asar')
        if not os.path.isfile(path):
            return None
        with _open(path) as fh:
            _four, header_size, _object_size, length = struct.unpack('<4I', _read_at(fh, 0, 16))
            entry = json.loads(_read_at(fh, 16, length))['files']['package.json']
            data = _read_at(fh, 8 + header_size + int(entry['offset']), min(entry['size'], MAX_TEXT_BYTES))
        return [json.loads(data).get('version')]

    # Other files

    # Return the versions in the resources of a Windows program, but not those of its engine
    def _read_program_versions(self):
        if not self.program.lower().endswith('.exe'):
            return []
        try:
            with _open(self.program) as fh:
                texts = peicon.read_version(fh)
        except READ_ERRORS:
            return []
        if ENGINE_PRODUCTS.match(texts.get('ProductName', '')):
            return []
        versions = [_clean_version(texts.get(name)) for name in ('ProductVersion', 'FileVersion')]
        return [i for i in versions if i and not UNREAL_VERSION.match(i)]

    def _read_version_file(self):
        for directory in self.parents[:3]:
            for name in ('version.txt', 'Version.txt', 'VERSION'):
                try:
                    text = _read_text(os.path.join(directory, name)).strip()
                except READ_ERRORS:
                    continue
                if len(text) <= MAX_VERSION_LENGTH and PLAIN_VERSION.match(text):
                    return text
        return ''
