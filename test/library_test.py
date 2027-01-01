#!/usr/bin/env python3
"""
    Test gui/library.py without a window
"""

import builtins
import json
import os
import sys
import tempfile
from unittest import mock

builtins._ = lambda text: text
SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, os.path.join(SRC, 'gui'))

import cheattable
import library

errors = 0

def check(name, condition, info=''):
    global errors
    if not condition:
        errors += 1
        print('FAILED: %s %s' % (name, info))

def check_error(name, function, kind):
    try:
        function()
    except kind:
        return
    check(name, False, 'no error')

def make_json(executable=None, **metadata):
    return json.dumps({'metadata': {'version': 2, **metadata},
                       'executable': {'name': executable, 'base_address': None, 'version': '1.0'},
                       'cheats': [{'description': 'a', 'address': '10', 'type': 'int8', 'value': 1}],
                       'other': 5}).encode()

def read(path):
    with open(path, 'rb') as f:
        return f.read()

with tempfile.TemporaryDirectory() as directory:
    directory = os.path.realpath(directory)
    root = os.path.join(directory, 'share', 'gameconqueror', 'cheats')
    lib = library.Library(root)
    def relative(path):
        return os.path.relpath(path, root)

    # names
    check('empty', lib.list_files() == [])
    names = []
    for args in ((None, '', '.json'), (None, '2', '.json'), ('Game.exe', '', '.json'), ('Game.exe', '', '.ct'),
                 ('Game.EXE', '1.2/3', '.json'), ('../..', '', '.json')):
        path = lib.get_new_path(*args)
        lib.write(path, make_json(args[0]))
        names.append(relative(path))
    check('names', names[:5] ==
          ['cheats.json', 'cheats [1].json', 'Game.exe/Game.json', 'Game.exe/Game [1].ct', 'Game.EXE/Game 1.2_3.json'],
          names)
    check('all are inside', all(lib.contains(os.path.normpath(os.path.join(root, i))) for i in names), names)
    check('list', sorted(map(relative, lib.list_files())) == sorted(names), lib.list_files())
    check('groups', [lib.get_group(os.path.normpath(os.path.join(root, i))) for i in ('a.json', 'b/a.ct', 'b/c/a.ct', '../a.ct', 'a.txt')]
          == ['', 'b', None, None, None])

    # information
    path = os.path.join(root, 'Game.exe', 'Game.json')
    os.utime(path, (1000000000, 1000000000))
    info = library.FileInfo(path)
    check('info', (info.version, info.cheats, info.note, info.executable, info.error) == ('1.0', 1, '', 'Game.exe', None))
    check('date of the file', info.created == info.updated and info.created.year == 2001)
    lib.set_info(path, note='abc')
    info = library.FileInfo(path)
    check('note', info.note == 'abc' and info.version == '1.0' and info.created.year == 2001 and
          info.updated.year > 2001, vars(info))
    lib.set_info(path, version='')
    data = json.loads(read(path))
    check('no version', library.FileInfo(path).version == '' and
          data['executable']['version'] == library.DEFAULT_GAME_VERSION)
    check('the rest is kept', data['other'] == 5 and data['cheats'][0]['description'] == 'a' and
          data['metadata']['version'] == 2)

    # store
    check('no store', library.FileInfo(path).store == '' and 'store' not in data['executable'])
    lib.set_info(path, store='gog')
    data = json.loads(read(path))
    check('store', library.FileInfo(path).store == 'gog' and data['executable']['store'] == 'gog' and
          data['executable']['name'] == 'Game.exe', data)
    lib.set_info(path, note='abc')
    check('store is kept', library.FileInfo(path).store == 'gog')
    lib.set_info(path, store='')
    check('store is removed', 'store' not in json.loads(read(path))['executable'])
    lib.set_info(path, store='New Store')
    check('unknown store', library.get_store_name(library.FileInfo(path).store) == 'New Store')
    lib.set_info(path, store='')
    check('store names', [library.get_store_name(library.clean_store(i)) for i in ('', ' Steam', 'other', 'epic')] ==
          ['', 'Steam', 'Other', 'Epic Games'])

    old = os.path.join(directory, 'old.json')
    with open(old, 'w') as f:
        json.dump({'cheat_list': [[False, 'a', 16, 'int8', '1', True]]}, f)
    lib.set_info(old, version='3', note='n')
    data = json.loads(read(old))
    check('format 1', data['metadata']['version'] == 1 and library.FileInfo(old).version == '3', data)

    table = cheattable.CheatTable()
    group = cheattable.Entry(cheattable.GROUP, 'group')
    value = cheattable.Entry(cheattable.VALUE, 'value', 'int32', '10')
    value.notes = 'some <notes>\x01'
    group.children = [value]
    table.entries = [group]
    outside = os.path.join(directory, 'table.xml')
    table.save(outside)
    check('no info in new tables', b'<GameConqueror>' not in read(outside))
    lib.set_info(outside, version='7', note='x & y')
    info = library.FileInfo(outside)
    check('table', (info.version, info.note, info.cheats) == ('7', 'x & y', 1), vars(info))
    lib.set_info(outside, store='epic')
    info = library.FileInfo(outside)
    check('store of a table', (info.store, info.version) == ('epic', '7'), vars(info))
    again = cheattable.CheatTable.load(outside)
    check('notes', again.entries[0].children[0].notes == 'some <notes>')
    again.save(outside)
    check('info is saved once', read(outside).count(b'<GameConqueror>') == 1 and
          library.FileInfo(outside).version == '7' and library.FileInfo(outside).store == 'epic')

    # Lua code
    lua_table = os.path.join(directory, 'lua.ct')
    cheattable.CheatTable.load(outside).save(lua_table)
    lib.set_lua(lua_table, 'print("<a>")\nx = 1')
    again = cheattable.CheatTable.load(lua_table)
    check('Lua code', again.lua == 'print("<a>")\nx = 1' and again.info['version'] == '7' and
          again.entries[0].children[0].notes == 'some <notes>', again.lua)
    lib.set_lua(lua_table, 'y = 2')
    check('Lua code is replaced', read(lua_table).count(b'<LuaScript>') == 1 and
          cheattable.CheatTable.load(lua_table).lua == 'y = 2')
    lib.set_lua(lua_table, ' ')
    check('Lua code is removed', b'LuaScript' not in read(lua_table))
    lib.set_lua(path, 'x = 1')
    data = json.loads(read(path))
    check('Lua code in JSON', library.read_lua(path) == data['lua'] == 'x = 1' and data['metadata']['version'] == 3 and
          data['other'] == 5, data)
    lib.set_lua(path, '')
    check('Lua code is removed from JSON', library.read_lua(path) == '' and 'lua' not in json.loads(read(path)))
    lib.set_lua(old, 'x = 1')
    check('Lua code in format 1', library.read_lua(old) == 'x = 1' and
          json.loads(read(old))['metadata']['version'] == 1)

    # raw text
    text_path = os.path.join(directory, 'text.json')
    def write_text(data):
        with open(text_path, 'wb') as f:
            f.write(data)
    for name, data in (('plain', 'ä\nb\n'.encode()), ('CRLF', b'a\r\nb\r\n'), ('UTF-8 mark', b'\xef\xbb\xbfa\nb'),
                       ('UTF-16', 'ä\nb'.encode('utf-16')), ('broken', b'{"a": 1'), ('empty', b'')):
        write_text(data)
        file = library.TextFile(lib, text_path)
        check('text without marks: ' + name, '\r' not in file.text and '\ufeff' not in file.text)
        file.write(file.text)
        check('text is kept: ' + name, read(text_path) == data, read(text_path))
        check('own change: ' + name, not file.was_changed())
    write_text(b'x')
    check('change by something else', file.was_changed())
    write_text(b'{"a": [1, 2.5]}')
    check('one line of JSON', library.TextFile(lib, text_path).text == '{\n  "a": [\n    1,\n    2.5\n  ]\n}\n')
    for data in (b'a\0b', b'\xff\xffab'):
        write_text(data)
        check_error('no text %s' % (data,), lambda: library.TextFile(lib, text_path), cheattable.TableError)

    # files that are not lists
    broken = os.path.join(root, 'broken.json')
    for text in ('', '{', '[]', '{"cheats": 1}', '<a/>', '[' * 100000):
        with open(broken, 'w') as f:
            f.write(text)
        check('broken %s' % (text[:20],), library.FileInfo(broken).error)
        check_error('import of %s' % (text[:20],), lambda: lib.import_file(broken), cheattable.TableError)
        check_error('note of %s' % (text[:20],), lambda: lib.set_info(broken, note='a'), cheattable.TableError)

    # rename
    path = lib.rename(path, 'New name.ct')
    check('rename', relative(path) == 'Game.exe/New name.json' and os.path.exists(path), path)
    check('dots in names', relative(lib.rename(path, 'New 1.2')) == 'Game.exe/New 1.2.json')
    path = lib.rename(os.path.join(root, 'Game.exe/New 1.2.json'), '../../escape')
    check('no other directory', os.path.dirname(path) == os.path.join(root, 'Game.exe'), path)
    check_error('empty name', lambda: lib.rename(path, ' .json'), OSError)
    lib.write(os.path.join(root, 'Game.exe', 'taken.json'), make_json())
    check_error('taken name', lambda: lib.rename(path, 'taken'), OSError)

    # import, duplicate, export, delete
    copy = lib.import_file(outside)
    check('import', relative(copy) == 'table.ct' and read(copy) == read(outside), copy)
    source = os.path.join(directory, 'x.json')
    with open(source, 'wb') as f:
        f.write(make_json('Other.exe'))
    check('import into a group', relative(lib.import_file(source)) == 'Other.exe/x.json')
    second = lib.import_file(source)
    check('import twice', relative(second) == 'Other.exe/x [1].json')
    check('duplicate', relative(lib.duplicate(second)) == 'Other.exe/x [2].json')
    lib.export(second, os.path.join(directory, 'exported.json'))
    check('export', read(os.path.join(directory, 'exported.json')) == read(second))
    child = {'description': 'b', 'candidates': {'restarts': 1, 'pointers': ['a+1, 2']}}
    check('no candidates in groups', json.loads(library.remove_candidates(json.dumps(
        {'cheats': [{'type': 'group', 'cheats': [child]}], 'candidates': 1}).encode())) ==
        {'cheats': [{'type': 'group', 'cheats': [{'description': 'b'}]}], 'candidates': 1})
    check('damaged files are not changed', library.remove_candidates(b'{"candidates": ') == b'{"candidates": ')
    for name in ('x', 'x [1]', 'x [2]'):
        lib.delete(os.path.join(root, 'Other.exe', name + '.json'))
    check('empty directories are deleted', not os.path.exists(os.path.join(root, 'Other.exe')))

    # executable
    def write_new(name, data):
        path = os.path.join(root, name)
        lib.write(path, data)
        return path
    data = json.loads(make_json('Old.exe', note='n'))
    data['executable']['base_address'] = '400000'
    path = write_new('Old.exe/e.json', json.dumps(data).encode())
    path = lib.set_executable(path, 'OLD.exe')
    data = json.loads(read(path))
    check('same program', relative(path) == 'OLD.exe/e.json' and data['executable']['base_address'] == '400000', data)
    write_new('New.exe/e.ct', read(outside))
    path = lib.set_executable(path, ' New.exe ')
    data = json.loads(read(path))
    check('move to a program', relative(path) == 'New.exe/e [1].json' and data['executable'] ==
          {'name': 'New.exe', 'base_address': None, 'version': '1.0'} and data['other'] == 5 and
          data['metadata']['note'] == 'n', data)
    check('the old directory is deleted', not os.path.exists(os.path.join(root, 'OLD.exe')))
    path = lib.set_executable(path, '')
    check('no program', relative(path) == 'e [1].json' and json.loads(read(path))['executable']['name'] is None, path)
    check('still no program', lib.set_executable(path, '') == path)
    path = lib.set_executable(write_new('t.ct', read(outside)), 'a/b.exe')
    info = library.FileInfo(path)
    check('table of a program', relative(path) == 'a_b.exe/t.ct' and
          (info.executable, info.version, info.note, info.error) == ('a/b.exe', '7', 'x & y', None), vars(info))
    path = write_new('wrong.json', make_json('Right.exe'))
    before = read(path)
    path = lib.set_executable(path, 'Right.exe')
    check('only the directory was wrong', relative(path) == 'Right.exe/wrong.json' and read(path) == before)
    check_error('impossible program', lambda: lib.set_executable(path, '../..'), OSError)
    check_error('program of a broken file', lambda: lib.set_executable(broken, 'a'), cheattable.TableError)
    check('the broken file stays', os.path.exists(broken))
    before = read(source)
    check('import for a program', relative(lib.import_file(source, 'Z.exe')) == 'Z.exe/x.json' and
          library.FileInfo(os.path.join(root, 'Z.exe', 'x.json')).executable == 'Z.exe' and read(source) == before)
    check('import for no program', relative(lib.import_file(source, '')) == 'x.json')
    copy = os.path.join(directory, 'outside.json')
    lib.export(source, copy)
    check('files outside are not moved', lib.set_executable(copy, 'Y.exe') == copy and
          library.FileInfo(copy).executable == 'Y.exe')

    # symbolic links
    link = os.path.join(root, 'link.json')
    os.symlink(source, link)
    os.symlink(directory, os.path.join(root, 'linked'))
    check('links are not listed', not any('link' in i for i in lib.list_files()))
    before = read(source)
    check_error('write to a link', lambda: lib.write(link, b'x'), OSError)
    check_error('write to a linked directory', lambda: lib.write(os.path.join(root, 'linked', 'x.json'), b'x'), OSError)
    check_error('move to a linked directory', lambda: lib.set_executable(path, 'linked'), OSError)
    check('it was not changed', library.FileInfo(path).executable == 'Right.exe')
    check('the target is the same', read(source) == before)

    # owner
    with mock.patch('os.geteuid', return_value=0), mock.patch('os.chown') as chown:
        other = library.Library(os.path.join(directory, 'home', '.local', 'share', 'cheats'), (1234, 5678))
        path = other.get_new_path('a', '', '.json')
        other.write(path, make_json())
        other.set_info(path, note='b')
        check('owner', len(chown.call_args_list) == 7 and all(c.args[1:] == (1234, 5678) for c in chown.call_args_list),
              chown.call_args_list)
        chown.reset_mock()
        other.set_info(source, note='b')
        check('files outside keep their owner', chown.call_args.args[1:] == (os.getuid(), os.stat(source).st_gid))

print('%d errors' % (errors,))
sys.exit(errors > 0)
