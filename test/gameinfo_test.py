#!/usr/bin/env python3
"""
    Test how gui/gameinfo.py finds the version and the store of games, with small files in their formats
"""

import builtins
import json
import lzma
import os
import struct
import sys
import tempfile
import zlib

builtins._ = lambda text: text
SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, os.path.join(SRC, 'gui'))

try:
    import gameinfo
    import misc
except (ImportError, ValueError) as e:
    print('skipped: %s' % (e,))
    sys.exit(77)

errors = 0

def check(name, result, expected):
    global errors
    if result != expected:
        errors += 1
        print('FAILED: %s: %r instead of %r' % (name, result, expected))

def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(data if isinstance(data, bytes) else data.encode())
    return path

def get_info(path, **environment):
    return tuple(gameinfo.Game(path, '', environment).get_info())


def unity_text(text):
    data = text.encode()
    return struct.pack('<I', len(data)) + data + b'\0' * (-len(data) % 4)

def make_unity(*versions):
    return b'\0' * 48 + unity_text('Studio') + unity_text('Game') + unity_text('public.app-category.games') \
        + struct.pack('<8I', 0, 1, 0, 0, 1920, 1080, 0, 1) + b''.join(unity_text(i) for i in versions) + b'\0' * 64

def make_unity_archive(contents, method):
    if method == 1:
        filters = [{'id': lzma.FILTER_LZMA1, 'dict_size': 1 << 16, 'lc': 3, 'lp': 0, 'pb': 2}]
        packed = struct.pack('<BI', 93, 1 << 16) + lzma.compress(contents, lzma.FORMAT_RAW, filters=filters)
    elif method == 3: # LZ4 with literals only
        packed = bytes([0xf0]) + b'\xff' * ((len(contents) - 15) // 255) + bytes([(len(contents) - 15) % 255]) + contents
    else:
        packed = contents
    info = b'\0' * 16 + struct.pack('>IIIH', 1, len(contents), len(packed), method)
    info += struct.pack('>IQQI', 1, 0, len(contents), 4) + b'globalgamemanagers\0'
    header = b'UnityFS\0' + struct.pack('>I', 8) + b'5.x.x\0' + b'2022.3.1f1\0'
    header += struct.pack('>Q3I', 0, len(info), len(info), 0x40)
    return header + b'\0' * (-len(header) % 16) + info + packed

def make_godot(version, pack_format):
    def text(string, padding=0):
        data = string.encode()
        # the length of a path includes the padding, but the one of a value does not
        padded = data + b'\0' * (-len(data) % 4 if padding else 0)
        return struct.pack('<I', len(padded if padding == 2 else data)) + padded
    value = struct.pack('<I', 4) + text(version, 1)
    settings = b'ECFG' + struct.pack('<I', 1) + text('application/config/version') + struct.pack('<I', len(value)) + value
    def make_index(offset):
        entries = b''
        for name, position, size in (('res://a.png', 0, 0), ('res://project.binary', offset, len(settings))):
            entries += text(name, 2) + struct.pack('<QQ', position, size) + b'\0' * 16
            entries += b'\0' * 4 if pack_format >= 2 else b''
        return struct.pack('<I', 2) + entries
    header = b'GDPC' + struct.pack('<4I', pack_format, 4, 1, 0)
    if pack_format == 1:
        header += b'\0' * 64
        return header + make_index(len(header) + len(make_index(0))) + settings
    if pack_format == 2:
        size = len(header) + 12 + 64 + len(make_index(0))
        return header + struct.pack('<IQ', 2, size) + b'\0' * 64 + make_index(0) + settings
    header += struct.pack('<IQQ', 2, 100, 100 + len(settings)) # the index is at the end
    return header + b'\0' * (100 - len(header)) + settings + make_index(0)

def make_pak(contents, pak_format, is_compressed, method_name=b'Zlib'):
    packed = zlib.compress(contents) if is_compressed else contents
    header = struct.pack('<3QI', 0, len(packed), len(contents), int(is_compressed)) + b'\0' * 20
    if is_compressed:
        start = len(header) + 4 + 16 + 5
        header += struct.pack('<IQQ', 1, start, start + len(packed))
    header += struct.pack('<BI', 0, 65536)
    data = b'x' * 32 # so the file does not start at 0
    offset = len(data)
    data += header + packed
    def text(name):
        return struct.pack('<I', len(name) + 1) + name + b'\0'
    index_offset = len(data)
    if pak_format < 10:
        index = text(b'../../../') + struct.pack('<I', 1) + text(b'Game/Config/DefaultGame.ini')
        index += struct.pack('<Q', offset) + header[8:]
    else:
        names = struct.pack('<I', 1) + text(b'Game/Config/') + struct.pack('<I', 1) + text(b'DefaultGame.ini') \
            + struct.pack('<i', 0)
        data += names
        index = text(b'../../../') + struct.pack('<IQI', 1, 0, 0)
        index += struct.pack('<IQQ', 1, index_offset, len(names)) + b'\0' * 20
        index_offset = len(data)
        entry = struct.pack('<4I', 0xe0000000 | int(is_compressed) << 23, offset, len(contents), len(packed))
        index += struct.pack('<I', len(entry)) + entry + struct.pack('<I', 0)
    footer = b'\0' * 17 + gameinfo.PAK_MAGIC + struct.pack('<IQQ', pak_format, index_offset, len(index)) + b'\0' * 20
    if pak_format == 9:
        footer += b'\0'
    if pak_format >= 8:
        footer += method_name.ljust(32, b'\0') + b'\0' * 128
    return data + index + footer

def make_program(**texts):
    def block(key, value):
        head = key.encode('utf-16le') + b'\0\0'
        head += b'\0' * (-(len(head) + 6) % 4)
        value = value.encode('utf-16le') + b'\0\0'
        data = struct.pack('<3H', 6 + len(head) + len(value), len(value) // 2, 1) + head + value
        return data + b'\0' * (-len(data) % 4)
    version = b'\0' * 8 + b''.join(block(*i) for i in texts.items())
    resources = b''
    for entry in (0x80000000 | 24, 0x80000000 | 48, 72): # the type, the name, the language
        resources += struct.pack('<12x2H', 0, 1) + struct.pack('<2I', 16, entry)
    resources += struct.pack('<4I', 0x1000 + 88, len(version), 0, 0) + version
    optional = struct.pack('<H', 0x20b).ljust(112, b'\0') + b'\0' * 16 + struct.pack('<2I', 0x1000, len(resources))
    header = b'MZ'.ljust(60, b'\0') + struct.pack('<I', 64)
    header += b'PE\0\0' + struct.pack('<2H12x2H', 0x8664, 1, len(optional), 0) + optional
    section = b'.rsrc\0\0\0' + struct.pack('<4I', len(resources), 0x1000, len(resources), 1024) + b'\0' * 16
    return (header + section).ljust(1024, b'\0') + resources


with tempfile.TemporaryDirectory() as directory:
    home = os.path.join(directory, 'home')
    os.mkdir(home)
    misc.get_user_home = lambda: home
    def path(*names):
        return os.path.join(directory, *names)

    # Unity
    for name, versions, expected in (('one', ('1.2.3',), '1.2.3'), ('three', ('1.0', '1.0', 'v2.0.7'), 'v2.0.7'),
                                     ('number', ('1074',), '1074'), ('default', ('1.0', '1.0', '0.1.0'), '0.1.0')):
        write(path('unity', name, 'Game_Data', 'globalgamemanagers'), make_unity(*versions))
        program = write(path('unity', name, 'Game.exe'), make_program(ProductVersion='2022.3.10f1'))
        check('Unity ' + name, get_info(program), (expected, ''))
    for method in (0, 1, 3):
        write(path('unityfs', str(method), 'Game_Data', 'data.unity3d'), make_unity_archive(make_unity('4.5'), method))
        check('Unity archive %d' % (method,), get_info(write(path('unityfs', str(method), 'Game.x86_64'), '')),
              ('4.5', ''))
    write(path('unity', 'bad', 'Game_Data', 'data.unity3d'), b'UnityFS\0\0')
    check('bad Unity', get_info(write(path('unity', 'bad', 'Game.x86_64'), '')), ('', ''))
    check('LZ4', gameinfo._decompress_lz4(b'\x35abc\x03\x00\x10d', 13), b'abc' * 4 + b'd')

    # Godot
    for pack_format in (1, 2, 3):
        pack = make_godot('1.4.%d' % (pack_format,), pack_format)
        program = write(path('godot%d' % (pack_format,), 'game.x86_64'), 'program')
        write(path('godot%d' % (pack_format,), 'game.pck'), pack)
        check('Godot %d' % (pack_format,), get_info(program), ('1.4.%d' % (pack_format,), ''))
    pack = make_godot('3.1', 2)
    program = write(path('godot', 'game'), b'program' + pack + struct.pack('<Q', len(pack)) + b'GDPC')
    check('Godot in the program', get_info(program), ('3.1', ''))

    # Unreal
    ini = b'[/Script/EngineSettings.GeneralProjectSettings]\r\nProjectID=1\r\nProjectVersion=1.40.17\r\n'
    for pak_format in (3, 5, 8, 9, 11):
        for is_compressed in (False, True):
            if pak_format < 5 and is_compressed:
                continue # its positions are from the start of the archive
            name = 'unreal%d%d' % (pak_format, is_compressed)
            program = write(path(name, 'Game', 'Binaries', 'Win64', 'Game-Win64-Shipping.exe'),
                            make_program(ProductVersion='++UE4+Release-4.27-CL-0'))
            pak = write(path(name, 'Game', 'Content', 'Paks', 'Game-WindowsNoEditor.pak'),
                        make_pak(ini, pak_format, is_compressed))
            check('Unreal %d %s' % (pak_format, is_compressed), get_info(program), ('1.40.17', ''))
    write(pak, make_pak(ini, 11, True, b'Oodle'))
    check('Unreal with Oodle', get_info(program), ('', ''))
    write(program, make_program(ProductVersion='main-CL-1234'))
    check('Unreal program', get_info(program), ('main-CL-1234', ''))
    write(path(name, 'Game', 'Config', 'DefaultGame.ini'), b'\xff\xfe' + ini.decode().encode('utf-16le'))
    check('Unreal file', get_info(program), ('1.40.17', ''))

    # other engines
    write(path('source', 'cstrike', 'steam.inf'), 'ClientVersion=1\r\nPatchVersion=1.38.7.9\r\nappID=240\r\n')
    check('Source', get_info(write(path('source', 'hl2_linux'), '')), ('1.38.7.9', ''))
    write(path('renpy', 'game', 'options.rpy'), 'define config.name = _("G")\ndefine config.version = "0.9"\n')
    os.mkdir(path('renpy', 'renpy'))
    check("Ren'Py", get_info(write(path('renpy', 'lib', 'py3-linux-x86_64', 'G'), '')), ('0.9', ''))
    package = json.dumps({'version': '3.2.1'}).encode()
    header = json.dumps({'files': {'package.json': {'size': len(package), 'offset': '2'}}}).encode()
    padded = header + b'\0' * (-len(header) % 4)
    write(path('electron', 'resources', 'app.asar'), struct.pack('<4I', 4, len(padded) + 8, len(padded) + 4, len(header))
          + padded + b'xx' + package)
    check('Electron', get_info(write(path('electron', 'game'), '')), ('3.2.1', ''))

    # Windows programs
    for texts, expected in (({'ProductName': 'Game', 'ProductVersion': '1, 8, 2, 0'}, '1.8.2.0'),
                            ({'ProductVersion': '1.0.0.1', 'FileVersion': '2.5'}, '2.5'),
                            ({'ProductVersion': '1.0.0.0'}, ''),
                            ({'ProductName': 'Godot Engine', 'ProductVersion': '4.2'}, '')):
        check('program %r' % (texts,), get_info(write(path('program', 'a.exe'), make_program(**texts))), (expected, ''))
    write(path('program', 'version.txt'), 'v1.5.2\n')
    check('version file', get_info(path('program', 'a.exe')), ('v1.5.2', ''))
    write(path('program', 'version.txt'), 'see the web page for 1.5.2\n')
    check('other text file', get_info(path('program', 'a.exe')), ('', ''))
    check('missing program', get_info(path('missing', 'a.exe')), ('', ''))

    # Steam
    apps = path('Steam', 'steamapps')
    write(os.path.join(apps, 'appmanifest_1.acf'), '"AppState"\n{\n\t"installdir"\t\t"Other"\n\t"buildid"\t\t"1"\n}\n')
    write(os.path.join(apps, 'appmanifest_2.acf'), '"AppState"\n{\n\t"installdir"\t\t"My Game"\n\t"buildid"\t\t"77"\n}\n')
    program = write(os.path.join(apps, 'common', 'My Game', 'bin', 'a.exe'), make_program(ProductVersion='1.0.0.1'))
    check('Steam build', get_info(program), ('build 77', 'steam'))
    write(program, make_program(ProductVersion='1.2'))
    check('Steam game with a version', get_info(program, STORE='gog'), ('1.2', 'steam'))

    # Heroic
    config = os.path.join(home, '.config', 'heroic')
    write(os.path.join(config, 'gog_store', 'installed.json'), json.dumps(
        {'installed': [{'install_path': path('games', 'A'), 'version': '1.41', 'is_dlc': False}]}))
    write(os.path.join(config, 'legendaryConfig', 'legendary', 'installed.json'), json.dumps({
        'dlc': {'install_path': path('games', 'B'), 'version': 'dlc', 'executable': ''},
        'game': {'install_path': path('games', 'B'), 'version': '2.31_hotfix', 'executable': 'b.exe'}}))
    check('GOG in Heroic', get_info(write(path('games', 'A', 'a.exe'), '')), ('1.41', 'gog'))
    check('Epic in Heroic', get_info(write(path('games', 'B', 'x64', 'b.exe'), '')), ('2.31_hotfix', 'epic'))
    check('similar name', get_info(write(path('games', 'A 2', 'a.exe'), '')), ('', ''))

    # files of the stores
    write(path('gog', 'goggame-12.info'), json.dumps({'gameId': '12', 'rootGameId': '12'}))
    write(path('gog', 'goggame-13.info'), json.dumps({'gameId': '13', 'rootGameId': '12'}))
    program = write(path('gog', 'a.exe'), '')
    check('GOG', get_info(program), ('', 'gog'))
    write(path('prefix', 'system.reg'), '[Software\\\\Wow6432Node\\\\GOG.com\\\\Games\\\\13] 1\n"ver"="9"\n\n'
          '[Software\\\\Wow6432Node\\\\GOG.com\\\\Games\\\\12] 1\n#time=1\n"path"="C:\\\\gog"\n"ver"="1.02"\n')
    check('GOG registry', get_info(program, WINEPREFIX=path('prefix')), ('1.02', 'gog'))
    write(path('goglinux', 'gameinfo'), 'Game\n1.6.8\n24\n')
    check('GOG for Linux', get_info(write(path('goglinux', 'game', 'a'), '')), ('1.6.8', 'gog'))
    prefix = path('epic')
    write(os.path.join(prefix, 'drive_c/ProgramData/Epic/EpicGamesLauncher/Data/Manifests/1.item'),
          json.dumps({'InstallLocation': 'C:\\Games\\Fun', 'AppVersionString': '5.6-a'}))
    os.makedirs(os.path.join(prefix, 'drive_c/Games/Fun/.egstore'))
    check('Epic', get_info(write(os.path.join(prefix, 'drive_c/Games/Fun/a.exe'), '')), ('5.6-a', 'epic'))
    write(path('bnet', '.build.info'), 'Branch!STRING:0|Active!DEC:1|Version!STRING:0\neu|0|1.1.1\nus|1|2.2.2\n')
    check('Battle.net', get_info(write(path('bnet', 'a.exe'), '')), ('2.2.2', 'battlenet'))
    check('umu', get_info(write(path('umu', 'a.exe'), ''), STORE='egs'), ('', 'epic'))
    check('umu without a store', get_info(path('umu', 'a.exe'), STORE='none'), ('', ''))

print('%d errors' % (errors,))
sys.exit(errors != 0)
